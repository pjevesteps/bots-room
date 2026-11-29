from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, File, UploadFile
from fastapi.responses import PlainTextResponse, Response
from playwright.sync_api import expect, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_URL = "http://127.0.0.1:8765"


def poll_until_stage(
    target_stage: str,
    base_url: str = BASE_URL,
    timeout: float = 12.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] = {}
    with httpx.Client(base_url=base_url, timeout=5.0) as client:
        while time.monotonic() < deadline:
            resp = client.get("/api/state")
            resp.raise_for_status()
            last_state = resp.json()
            if last_state.get("stage") == target_stage:
                return last_state
            time.sleep(0.05)
    raise AssertionError(
        f"Timed out waiting for stage={target_stage!r}; last state stage={last_state.get('stage')!r}"
    )


def _start_bots_room_server(
    data_dir: Path,
    port: int,
    structural_backend_url: str,
    structural_office_url: str | None = None,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["BOTS_ROOM_DATA_DIR"] = str(data_dir)
    env["PIPELINE_STEP_DELAY"] = "0.05"
    env["STRUCTURAL_BACKEND_URL"] = structural_backend_url
    if structural_office_url is not None:
        env["STRUCTURAL_OFFICE_URL"] = structural_office_url
    env["STRUCT_AI_DISABLE_GENAI"] = "1"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn on :{port} exited prematurely with code {proc.returncode}")
        try:
            resp = httpx.get(f"{base_url}/api/state", timeout=1.0)
            if resp.status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.1)

    proc.terminate()
    proc.wait(timeout=5)
    raise RuntimeError(f"Timed out waiting for uvicorn server on {base_url}")


@pytest.fixture(scope="session")
def server_data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    data_dir = tmp_path_factory.mktemp("bots_room_e2e")
    # Point to a closed port so baseline tests deterministically verify standalone fallback mode
    proc = _start_bots_room_server(
        data_dir=data_dir,
        port=8765,
        structural_backend_url="http://127.0.0.1:19999",
    )
    try:
        yield data_dir
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture(autouse=True)
def reset_between_tests(server_data_dir: Path) -> None:
    resp = httpx.post(f"{BASE_URL}/api/reset", json={"clear_files": True}, timeout=10.0)
    resp.raise_for_status()


def test_happy_path_pipeline_and_disk_artifacts(server_data_dir: Path) -> None:
    resp = httpx.post(
        f"{BASE_URL}/api/run",
        json={"project_id": "E2E-PASS-01", "simulate_qa_error": False},
        timeout=5.0,
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "started", "project_id": "E2E-PASS-01"}

    state = poll_until_stage("awaiting_approval")
    assert state["project_id"] == "E2E-PASS-01"
    assert state["requires_human_approval"] is True
    assert state["manager_location"] == "lounge"
    assert state["bridge_connected"] is False

    grids_file = server_data_dir / "01_design_studio" / "E2E-PASS-01_grids_and_openings.json"
    struct_file = server_data_dir / "01_design_studio" / "E2E-PASS-01_structural_schedule.json"
    boq_file = server_data_dir / "02_build_line" / "E2E-PASS-01_BOQ_Audit.csv"

    assert grids_file.exists()
    assert struct_file.exists()
    assert boq_file.exists()

    grids_data = json.loads(grids_file.read_text(encoding="utf-8"))
    assert grids_data["project_id"] == "E2E-PASS-01"
    assert grids_data["summary"]["total_opening_deduction_sqm"] > 0

    struct_data = json.loads(struct_file.read_text(encoding="utf-8"))
    assert "NSCP 2015" in struct_data["design_codes"]
    assert len(struct_data["member_schedule"]["columns"]) >= 1

    with boq_file.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) > 0
    for row in rows:
        gross = float(row["Gross_Area_sqm"])
        deductions = float(row["Deductions_sqm"])
        net = float(row["Net_Area_sqm"])
        assert deductions > 0
        assert abs((gross - deductions) - net) < 1e-2

    approve_resp = httpx.post(f"{BASE_URL}/api/approve", timeout=5.0)
    assert approve_resp.status_code == 200
    final_state = httpx.get(f"{BASE_URL}/api/state", timeout=5.0).json()
    assert final_state["stage"] == "shipped"
    assert final_state["requires_human_approval"] is False

    ship_dir = server_data_dir / "03_ready_to_ship"
    assert (ship_dir / "E2E-PASS-01_grids_and_openings.json").exists()
    assert (ship_dir / "E2E-PASS-01_structural_schedule.json").exists()
    assert (ship_dir / "E2E-PASS-01_BOQ_Audit.csv").exists()


def test_qa_rejection_gate(server_data_dir: Path) -> None:
    resp = httpx.post(
        f"{BASE_URL}/api/run",
        json={"project_id": "E2E-FAIL-01", "simulate_qa_error": True},
        timeout=5.0,
    )
    assert resp.status_code == 200

    state = poll_until_stage("qa_blocked")
    assert state["agents"]["qa_inspector"]["status"] == "alert"
    assert state["requires_human_approval"] is False

    approve_resp = httpx.post(f"{BASE_URL}/api/approve", timeout=5.0)
    assert approve_resp.status_code == 400
    assert approve_resp.json()["status"] == "rejected"

    ship_dir = server_data_dir / "03_ready_to_ship"
    shipped_files = [p for p in ship_dir.iterdir() if p.name != ".gitkeep"]
    assert shipped_files == []


def test_file_upload_triggers_pipeline(server_data_dir: Path) -> None:
    dummy_pdf = b"%PDF-1.4\n% Bots Room E2E dummy floor plan\n%%EOF\n"
    resp = httpx.post(
        f"{BASE_URL}/api/upload",
        files={"file": ("tower_floor_01.pdf", dummy_pdf, "application/pdf")},
        timeout=5.0,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "started"

    saved_plan = server_data_dir / "00_inbox" / "tower_floor_01.pdf"
    assert saved_plan.exists()

    state = poll_until_stage("awaiting_approval")
    assert state["project_id"] == body["project_id"]
    assert state["requires_human_approval"] is True


def test_browser_ui_and_websocket_sync(server_data_dir: Path) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto(BASE_URL, wait_until="domcontentloaded")
            expect(page.locator("#ws-status")).to_have_text("LIVE WS", timeout=5000)
            expect(page.locator("#btn-approve")).to_be_disabled()

            page.locator("#btn-run").click()
            expect(page.locator("#btn-approve")).to_be_enabled(timeout=10000)

            page.locator("#btn-approve").click()
            expect(page.locator("#stage-badge")).to_have_text("SHIPPED", timeout=5000)
        finally:
            browser.close()


def test_deliverables_endpoint_and_file_download(server_data_dir: Path) -> None:
    resp = httpx.post(
        f"{BASE_URL}/api/run",
        json={"project_id": "E2E-DELIV-01", "simulate_qa_error": False},
        timeout=5.0,
    )
    assert resp.status_code == 200
    poll_until_stage("awaiting_approval")

    deliv_resp = httpx.get(f"{BASE_URL}/api/deliverables/E2E-DELIV-01", timeout=5.0)
    assert deliv_resp.status_code == 200
    payload = deliv_resp.json()
    assert payload["project_id"] == "E2E-DELIV-01"
    assert payload["qa_summary"]["passed"] is True
    assert "NSCP 2015" in payload["qa_summary"]["code_standard"]
    assert len(payload["bom_rows"]) > 0
    assert {"item", "description", "qty", "unit", "total"}.issubset(payload["bom_rows"][0].keys())
    assert len(payload["artifacts"]) >= 3

    first_url = payload["artifacts"][0]["download_url"]
    dl_resp = httpx.get(f"{BASE_URL}{first_url}", timeout=5.0)
    assert dl_resp.status_code == 200
    assert len(dl_resp.content) > 0

    # Path traversal must be rejected with 400 or 404
    trav_encoded = httpx.get(f"{BASE_URL}/api/files/design_studio/..%2Fserver.py", timeout=5.0)
    assert trav_encoded.status_code in (400, 404)
    trav_raw = httpx.get(f"{BASE_URL}/api/files/design_studio/../server.py", timeout=5.0)
    assert trav_raw.status_code in (400, 404)


def _build_mock_structural_app(
    initial_failing_beam: bool = False,
    overrides_received: list[dict[str, Any]] | None = None,
) -> FastAPI:
    mock_app = FastAPI(title="Mock Structural AI Office")
    projects: dict[str, dict[str, Any]] = {}
    beam_state: dict[str, Any] = {
        "member_id": 1,
        "section_id": "B-2F-1",
        "floor_level": "2F",
        "width_mm": 300.0,
        "depth_mm": 400.0,
        "length_m": 6.0,
        "mu_neg_start_knm": 185.0,
        "mu_pos_mid_knm": 135.0,
        "mu_neg_end_knm": 185.0,
        "vu_max_kn": 158.0,
        "status": "FAIL" if initial_failing_beam else "PASS",
        "governing_dcr": 1.28 if initial_failing_beam else 0.72,
    }

    @mock_app.get("/api/health")
    def health():
        return {"status": "ok", "version": "mock-0.1"}

    @mock_app.post("/api/projects")
    def create_project(payload: dict[str, Any]):
        pid = payload["project_info"]["project_id"]
        projects[pid] = payload
        return {"saved": True, "project_id": pid}

    @mock_app.get("/api/projects/{project_id}")
    def get_project(project_id: str):
        if project_id not in projects:
            return Response(status_code=404)
        return projects[project_id]

    @mock_app.post("/api/projects/{project_id}/pdf-imports")
    async def upload_pdf(project_id: str, file: UploadFile = File(...)):
        await file.read()
        return {"doc_id": "doc-mock-01", "filename": file.filename}

    @mock_app.post("/api/projects/{project_id}/geometry/generate")
    def gen_geom(project_id: str):
        return {"generated_at": "2026-01-01T00:00:00Z", "nodes": [], "members": []}

    @mock_app.post("/api/projects/{project_id}/sizing/auto-size")
    def auto_size(project_id: str):
        return {"generated_at": "2026-01-01T00:00:00Z", "sections": []}

    @mock_app.post("/api/projects/{project_id}/loads/generate")
    def gen_loads(project_id: str):
        return {"generated_at": "2026-01-01T00:00:00Z"}

    def _passing_analysis() -> dict[str, Any]:
        return {
            "generated_at": "2026-01-01T00:00:00Z",
            "source": "internal_dsm",
            "beam_designs": [dict(beam_state)],
            "column_designs": [{"member_id": 2, "status": "PASS", "governing_dcr": 0.65}],
            "footing_designs": [{"footing_tag": "F1", "status": "PASS", "governing_dcr": 0.58}],
            "story_drifts": [{"story": "2F", "status": "PASS"}],
            "footing_clashes": [],
            "smrf_joint_checks": [
                {
                    "joint_node_id": 5,
                    "floor_level": "2F",
                    "scwb_ratio": 1.45,
                    "scwb_status": "PASS",
                    "joint_shear_status": "PASS",
                }
            ],
        }

    @mock_app.post("/api/projects/{project_id}/design/run")
    def run_design(project_id: str):
        return _passing_analysis()

    @mock_app.patch("/api/projects/{project_id}/design/override-member")
    def override_member(project_id: str, payload: dict[str, Any]):
        if overrides_received is not None:
            overrides_received.append(payload)
        upd = payload.get("updates") or {}
        if "width_mm" in upd:
            beam_state["width_mm"] = float(upd["width_mm"])
        if "depth_mm" in upd:
            beam_state["depth_mm"] = float(upd["depth_mm"])
        beam_state["bars_top_start"] = upd.get("bars_top_start", "4-20mm")
        beam_state["bars_bot_mid"] = upd.get("bars_bot_mid", "3-20mm")
        beam_state["bars_top_end"] = upd.get("bars_top_end", "4-20mm")
        beam_state["stirrups_support"] = upd.get("stirrups_support", "10mm @ 100mm")
        beam_state["stirrups_midspan"] = upd.get("stirrups_midspan", "10mm @ 150mm")
        beam_state["governing_dcr"] = 0.76
        beam_state["status"] = "PASS"
        return _passing_analysis()

    @mock_app.post("/api/projects/{project_id}/design/auto-resolve")
    def auto_resolve(project_id: str, payload: dict[str, Any] | None = None):
        return {
            "converged": True,
            "iterations_run": 1,
            "history": [],
            "analysis_design": _passing_analysis(),
        }

    @mock_app.post("/api/projects/{project_id}/cad/generate")
    def gen_cad(project_id: str):
        return {"generated_at": "2026-01-01T00:00:00Z", "sheets": [{"sheet_no": "S-1"}]}

    @mock_app.get("/api/projects/{project_id}/cad/download/dxf")
    def dl_dxf(project_id: str):
        return Response(content=b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n", media_type="application/dxf")

    @mock_app.get("/api/projects/{project_id}/cad/download/pdf")
    def dl_cad_pdf(project_id: str):
        return Response(content=b"%PDF-1.4\n% Mock CAD Plans\n%%EOF\n", media_type="application/pdf")

    @mock_app.post("/api/projects/{project_id}/reports/generate")
    def gen_report(project_id: str):
        return {"generated_at": "2026-01-01T00:00:00Z", "bom": {"grand_total_cost_php": 1250000.0}}

    @mock_app.get("/api/projects/{project_id}/reports/download/bom-csv")
    def dl_bom_csv(project_id: str):
        csv_body = (
            "Item_No,Description,Quantity,Unit,Unit_Cost_PHP,Material_Cost_PHP,Labor_Cost_PHP,Total_Cost_PHP\n"
            "1.01,Structural Concrete (fc'=28 MPa),48.50,m3,6500.00,315250.00,110337.50,425587.50\n"
            "1.02,Deformed Reinforcing Steel Bars (PNS 49 Grade 60),6420.00,kg,52.00,333840.00,116844.00,450684.00\n"
        )
        return PlainTextResponse(content=csv_body, media_type="text/csv")

    @mock_app.get("/api/projects/{project_id}/reports/download/pdf")
    def dl_rep_pdf(project_id: str):
        return Response(content=b"%PDF-1.4\n% Mock NBCP Report\n%%EOF\n", media_type="application/pdf")

    @mock_app.get("/api/projects/{project_id}/reports/download/docx")
    def dl_rep_docx(project_id: str):
        return Response(
            content=b"PK\x03\x04MockDocxPayload",
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    return mock_app


def test_live_structural_bridge_with_mock_backend(tmp_path: Path) -> None:
    mock_app = _build_mock_structural_app()
    config = uvicorn.Config(mock_app, host="127.0.0.1", port=8766, log_level="error")
    mock_server = uvicorn.Server(config)
    thread = threading.Thread(target=mock_server.run, daemon=True)
    thread.start()

    # Wait for mock backend on :8766
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            r = httpx.get("http://127.0.0.1:8766/api/health", timeout=1.0)
            if r.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.05)

    bridge_data_dir = tmp_path / "bridge_e2e"
    bridge_proc = _start_bots_room_server(
        data_dir=bridge_data_dir,
        port=8767,
        structural_backend_url="http://127.0.0.1:8766",
    )
    bridge_url = "http://127.0.0.1:8767"

    try:
        init_state = httpx.get(f"{bridge_url}/api/state", timeout=5.0).json()
        assert init_state["bridge_connected"] is True
        assert init_state["structural_backend_url"] == "http://127.0.0.1:8766"

        run_resp = httpx.post(
            f"{bridge_url}/api/run",
            json={"project_id": "BRIDGE-01", "simulate_qa_error": False},
            timeout=5.0,
        )
        assert run_resp.status_code == 200

        state = poll_until_stage("awaiting_approval", base_url=bridge_url)
        assert state["bridge_connected"] is True
        assert state["requires_human_approval"] is True

        assert (bridge_data_dir / "01_design_studio" / "BRIDGE-01_ProjectState.json").exists()
        assert (bridge_data_dir / "01_design_studio" / "BRIDGE-01_AnalysisDesignState.json").exists()
        assert (bridge_data_dir / "02_build_line" / "BRIDGE-01_PNS49_BOM.csv").exists()
        assert (bridge_data_dir / "02_build_line" / "BRIDGE-01_Structural_Plans.dxf").exists()
        assert (bridge_data_dir / "02_build_line" / "BRIDGE-01_NBCP_Report.pdf").exists()
        assert (bridge_data_dir / "02_build_line" / "BRIDGE-01_NBCP_Report.docx").exists()

        approve_resp = httpx.post(f"{bridge_url}/api/approve", timeout=5.0)
        assert approve_resp.status_code == 200
        shipped_state = httpx.get(f"{bridge_url}/api/state", timeout=5.0).json()
        assert shipped_state["stage"] == "shipped"
        assert (bridge_data_dir / "03_ready_to_ship" / "BRIDGE-01_PNS49_BOM.csv").exists()
    finally:
        bridge_proc.terminate()
        try:
            bridge_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            bridge_proc.kill()
            bridge_proc.wait(timeout=5)
        mock_server.should_exit = True
        thread.join(timeout=5)


def test_lounge_review_modal_in_playwright(server_data_dir: Path) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto(BASE_URL, wait_until="domcontentloaded")
            expect(page.locator("#ws-status")).to_have_text("LIVE WS", timeout=5000)
            expect(page.locator("#bridge-status")).to_have_text("BRIDGE: FALLBACK", timeout=5000)

            page.locator("#btn-run").click()
            expect(page.locator("#btn-approve")).to_be_enabled(timeout=10000)

            page.locator("#btn-inspect").click()
            expect(page.locator("#review-modal")).to_have_class("modal-backdrop open", timeout=5000)
            expect(page.locator("#review-modal .bom-table tbody tr").first).to_be_visible(timeout=5000)
            expect(page.locator("#review-modal .artifact-link").first).to_be_visible(timeout=5000)
            expect(page.locator("#btn-modal-approve")).to_be_enabled(timeout=5000)

            page.locator("#btn-modal-approve").click()
            expect(page.locator("#stage-badge")).to_have_text("SHIPPED", timeout=5000)
        finally:
            browser.close()


def test_struct_ai_beam_workflow(server_data_dir: Path) -> None:
    resp = httpx.post(
        f"{BASE_URL}/api/run",
        json={
            "project_id": "BEAM-AI-01",
            "simulate_qa_error": False,
            "mode": "struct_ai_beam",
            "prompt": (
                "Design a 2-span continuous RC beam (6.0 m + 6.0 m), b=300 mm, h=550 mm, "
                "f'c=28 MPa, SDL=18 kN/m, LL=12 kN/m per NSCP 2015."
            ),
        },
        timeout=5.0,
    )
    assert resp.status_code == 200

    state = poll_until_stage("awaiting_approval", timeout=25.0)
    assert state["project_id"] == "BEAM-AI-01"
    assert state["requires_human_approval"] is True
    assert state["manager_location"] == "lounge"

    design_dir = server_data_dir / "01_design_studio"
    build_dir = server_data_dir / "02_build_line"
    assert (design_dir / "BEAM-AI-01_model_spec.json").exists()
    assert (design_dir / "BEAM-AI-01_design_results.json").exists()
    assert (design_dir / "BEAM-AI-01_calculation_sheet.md").exists()
    assert (build_dir / "BEAM-AI-01_fea_results.json").exists()
    assert (build_dir / "BEAM-AI-01_bmd_sfd.png").exists()

    deliv = httpx.get(f"{BASE_URL}/api/deliverables/BEAM-AI-01", timeout=5.0).json()
    assert deliv["qa_summary"]["passed"] is True
    assert len(deliv["artifacts"]) >= 5
    assert deliv["diagram_url"] == "/api/files/build_line/BEAM-AI-01_bmd_sfd.png"
    assert isinstance(deliv["calculation_sheet_md"], str)
    assert len(deliv["calculation_sheet_md"]) > 50

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto(BASE_URL, wait_until="domcontentloaded")
            expect(page.locator("#ws-status")).to_have_text("LIVE WS", timeout=5000)
            page.locator("#btn-inspect").click()
            expect(page.locator("#review-modal")).to_have_class("modal-backdrop open", timeout=5000)
            expect(page.locator("#review-diagram-preview img")).to_be_visible(timeout=5000)
            expect(page.locator("#review-calc-sheet")).to_be_visible(timeout=5000)
        finally:
            browser.close()

    approve_resp = httpx.post(f"{BASE_URL}/api/approve", timeout=5.0)
    assert approve_resp.status_code == 200
    final_state = httpx.get(f"{BASE_URL}/api/state", timeout=5.0).json()
    assert final_state["stage"] == "shipped"

    ship_dir = server_data_dir / "03_ready_to_ship"
    assert (ship_dir / "BEAM-AI-01_model_spec.json").exists()
    assert (ship_dir / "BEAM-AI-01_fea_results.json").exists()
    assert (ship_dir / "BEAM-AI-01_design_results.json").exists()
    assert (ship_dir / "BEAM-AI-01_bmd_sfd.png").exists()


def test_structural_office_workflow(tmp_path: Path) -> None:
    """
    E2E test for mode='structural_office' (Building AI Agent) using a lightweight
    ephemeral-port mock HTTP server bound to ('127.0.0.1', 0).
    Verifies auto-resolve, footing clash merge, 01_design_studio summary,
    02_build_line OBO/BOM/DXF exports, and lounge awaiting_approval gate.
    """
    state_flags = {"resolved": False, "merged": False}

    def _current_analysis() -> dict[str, Any]:
        beam_status = "PASS" if state_flags["resolved"] else "FAIL"
        beam_dcr = 0.78 if state_flags["resolved"] else 1.24
        clashes = [] if state_flags["merged"] else [{"node_a": 1, "node_b": 2, "overlap_m": 0.25}]
        combined = [{"combined_id": "CF-1", "merged_node_ids": [1, 2]}] if state_flags["merged"] else []
        return {
            "generated_at": "2026-01-01T00:00:00Z",
            "source": "internal_dsm",
            "beam_designs": [{"member_id": 10, "status": beam_status, "governing_dcr": beam_dcr}],
            "column_designs": [{"member_id": 1, "status": "PASS", "governing_dcr": 0.68}],
            "footing_designs": [{"footing_tag": "F1", "status": "PASS", "governing_dcr": 0.62}],
            "combined_footing_designs": combined,
            "story_drifts": [{"floor_level": "2F", "status": "PASS"}],
            "footing_clashes": clashes,
            "footing_coverage_ratio": 0.28,
        }

    class MockOfficeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, content_type: str, raw: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/api/projects/DEMO-001":
                self._send_json(
                    200,
                    {
                        "project_info": {
                            "project_id": "DEMO-001",
                            "project_name": "Mock 3-Story RC Building",
                            "location": "Manila, Philippines",
                            "design_code": "NSCP 2015",
                        },
                        "levels": [
                            {"id": "BASE", "elevation_m": 0.0},
                            {"id": "2F", "elevation_m": 3.5},
                            {"id": "ROOF", "elevation_m": 7.0},
                        ],
                        "structural_model": {
                            "nodes": [{"node_id": 1}, {"node_id": 2}],
                            "members": [
                                {"member_id": 1, "member_type": "column"},
                                {"member_id": 10, "member_type": "primary_beam"},
                            ],
                        },
                        "foundation_system": "isolated_combined",
                        "soil_investigation": {
                            "allowable_bearing_kpa": 150.0,
                            "soil_unit_weight_kn_m3": 18.0,
                            "embedment_depth_m": 1.5,
                            "subgrade_modulus_ks_kn_m3": 18000.0,
                        },
                        "analysis_design": _current_analysis(),
                    },
                )
            elif self.path == "/api/projects/DEMO-001/reports/download/pdf":
                self._send_bytes(200, "application/pdf", b"%PDF-1.4\n% Mock OBO Report\n%%EOF\n")
            elif self.path == "/api/projects/DEMO-001/reports/download/bom-csv":
                csv_bytes = (
                    "Item_No,Description,Quantity,Unit,Total_Cost_PHP\n"
                    "1.01,Structural Concrete,42.00,m3,294000.00\n"
                ).encode("utf-8")
                self._send_bytes(200, "text/csv", csv_bytes)
            elif self.path == "/api/projects/DEMO-001/cad/download/dxf":
                self._send_bytes(200, "application/dxf", b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n")
            else:
                self._send_json(404, {"detail": f"Unknown path {self.path}"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/projects/DEMO-001/design/run":
                self._send_json(200, _current_analysis())
            elif self.path == "/api/projects/DEMO-001/design/auto-resolve":
                state_flags["resolved"] = True
                self._send_json(
                    200,
                    {
                        "converged": True,
                        "iterations_run": 1,
                        "analysis_design": _current_analysis(),
                    },
                )
            elif self.path == "/api/projects/DEMO-001/design/merge-footings":
                state_flags["merged"] = True
                self._send_json(200, _current_analysis())
            else:
                self._send_json(404, {"detail": f"Unknown POST {self.path}"})

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                self.rfile.read(length)
            if self.path == "/api/projects/DEMO-001/design/soil-parameters":
                self._send_json(200, _current_analysis())
            else:
                self._send_json(404, {"detail": f"Unknown PUT {self.path}"})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockOfficeHandler)
    mock_port = httpd.server_address[1]
    mock_url = f"http://127.0.0.1:{mock_port}"
    mock_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    mock_thread.start()

    office_data_dir = tmp_path / "office_agent_e2e"
    office_proc = _start_bots_room_server(
        data_dir=office_data_dir,
        port=8768,
        structural_backend_url="http://127.0.0.1:19999",
        structural_office_url=mock_url,
    )
    office_bots_url = "http://127.0.0.1:8768"

    try:
        resp = httpx.post(
            f"{office_bots_url}/api/run",
            json={
                "project_id": "DEMO-001",
                "mode": "structural_office",
                "prompt": "Run full 3D DSM analysis, auto-resolve failures, merge clashing footings, and export OBO package.",
            },
            timeout=5.0,
        )
        assert resp.status_code == 200

        state = poll_until_stage("awaiting_approval", base_url=office_bots_url, timeout=25.0)
        assert state["project_id"] == "DEMO-001"
        assert state["manager_location"] == "lounge"
        assert state["requires_human_approval"] is True
        assert state["qa_summary"]["passed"] is True
        assert state_flags["resolved"] is True
        assert state_flags["merged"] is True

        summary_path = office_data_dir / "01_design_studio" / "DEMO-001_building_summary.json"
        assert summary_path.exists()
        summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary_data["final_metrics"]["failing_count"] == 0
        assert summary_data["final_metrics"]["remaining_clashes"] == 0

        build_dir = office_data_dir / "02_build_line"
        assert (build_dir / "DEMO-001_OBO_Calculation_Report.pdf").exists()
        assert (build_dir / "DEMO-001_PNS49_BOM.csv").exists()
        assert (build_dir / "DEMO-001_Structural_Plans.dxf").exists()

        approve_resp = httpx.post(f"{office_bots_url}/api/approve", timeout=5.0)
        assert approve_resp.status_code == 200
        ship_dir = office_data_dir / "03_ready_to_ship"
        assert (ship_dir / "DEMO-001_building_summary.json").exists()
        assert (ship_dir / "DEMO-001_OBO_Calculation_Report.pdf").exists()
    finally:
        office_proc.terminate()
        try:
            office_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            office_proc.kill()
            office_proc.wait(timeout=5)
        httpd.shutdown()
        httpd.server_close()
        mock_thread.join(timeout=5)


def test_hybrid_redesign_workflow(tmp_path: Path) -> None:
    overrides_log: list[dict[str, Any]] = []
    mock_app = _build_mock_structural_app(
        initial_failing_beam=True,
        overrides_received=overrides_log,
    )
    config = uvicorn.Config(mock_app, host="127.0.0.1", port=8769, log_level="error")
    mock_server = uvicorn.Server(config)
    thread = threading.Thread(target=mock_server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            r = httpx.get("http://127.0.0.1:8769/api/health", timeout=1.0)
            if r.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.05)

    hybrid_data_dir = tmp_path / "hybrid_e2e"
    hybrid_proc = _start_bots_room_server(
        data_dir=hybrid_data_dir,
        port=8770,
        structural_backend_url="http://127.0.0.1:8769",
    )
    hybrid_url = "http://127.0.0.1:8770"

    try:
        run_resp = httpx.post(
            f"{hybrid_url}/api/run",
            json={
                "project_id": "HYBRID-01",
                "mode": "hybrid_redesign",
                "simulate_qa_error": False,
            },
            timeout=5.0,
        )
        assert run_resp.status_code == 200

        state = poll_until_stage("awaiting_approval", base_url=hybrid_url, timeout=30.0)
        assert state["project_id"] == "HYBRID-01"
        assert state["requires_human_approval"] is True
        assert state["qa_summary"]["passed"] is True

        # Verify struct-AI resized the failing beam and pushed override back to :8769
        assert len(overrides_log) == 1
        assert overrides_log[0]["target_type"] == "beam"
        assert overrides_log[0]["target_id"] == "1"
        assert float(overrides_log[0]["updates"]["depth_mm"]) > 400.0

        deliv = httpx.get(f"{hybrid_url}/api/deliverables/HYBRID-01", timeout=5.0).json()
        assert len(deliv["redesign_summary"]) == 1
        item = deliv["redesign_summary"][0]
        assert item["before"]["governing_dcr"] == 1.28
        assert item["before"]["status"] == "FAIL"
        assert item["after"]["governing_dcr"] <= 1.0
        assert item["after"]["status"] == "PASS"
        assert float(item["after"]["depth_mm"]) > float(item["before"]["depth_mm"])

        approve_resp = httpx.post(f"{hybrid_url}/api/approve", timeout=5.0)
        assert approve_resp.status_code == 200
        shipped_state = httpx.get(f"{hybrid_url}/api/state", timeout=5.0).json()
        assert shipped_state["stage"] == "shipped"
        assert (hybrid_data_dir / "03_ready_to_ship" / "HYBRID-01_hybrid_redesign.json").exists()
        assert (hybrid_data_dir / "03_ready_to_ship" / "HYBRID-01_PNS49_BOM.csv").exists()
    finally:
        hybrid_proc.terminate()
        try:
            hybrid_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            hybrid_proc.kill()
            hybrid_proc.wait(timeout=5)
        mock_server.should_exit = True
        thread.join(timeout=5)


def test_engineering_standards_persistence_and_worker_propagation(
    server_data_dir: Path,
) -> None:
    std_resp = httpx.post(
        f"{BASE_URL}/api/settings/standards",
        json={
            "fc_mpa": 35.0,
            "fy_mpa": 275.0,
            "seismic_zone": 2,
            "ext_paint_rate": 510.0,
            "int_paint_rate": 395.0,
        },
        timeout=5.0,
    )
    assert std_resp.status_code == 200
    updated_std = std_resp.json()["engineering_standards"]
    assert updated_std["fc_mpa"] == 35.0
    assert updated_std["fy_mpa"] == 275.0
    assert updated_std["seismic_zone"] == 2
    assert updated_std["ext_paint_rate"] == 510.0
    assert updated_std["int_paint_rate"] == 395.0

    # 1. Verify office_bridge fallback BOQ and structural schedule use updated standards
    run_resp = httpx.post(
        f"{BASE_URL}/api/run",
        json={"project_id": "STD-BOQ-01", "mode": "office_bridge"},
        timeout=5.0,
    )
    assert run_resp.status_code == 200
    poll_until_stage("awaiting_approval", timeout=15.0)

    sched_file = server_data_dir / "01_design_studio" / "STD-BOQ-01_structural_schedule.json"
    sched_data = json.loads(sched_file.read_text(encoding="utf-8"))
    assert sched_data["materials"]["fc_prime_mpa"] == 35.0
    assert sched_data["materials"]["fy_main_rebar_mpa"] == 275.0
    assert "Zone 2" in sched_data["seismic_zone"]

    boq_file = server_data_dir / "02_build_line" / "STD-BOQ-01_BOQ_Audit.csv"
    with boq_file.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    ext_rows = [r for r in rows if "Exterior Wall" in r["Description"]]
    int_rows = [r for r in rows if "Interior Partition" in r["Description"]]
    assert float(ext_rows[0]["Unit_Rate_PHP"]) == 510.0
    assert float(int_rows[0]["Unit_Rate_PHP"]) == 395.0

    # 2. Soft reset preserves engineering_standards
    soft_reset = httpx.post(f"{BASE_URL}/api/reset", json={"clear_files": False}, timeout=5.0)
    assert soft_reset.status_code == 200
    state_after_reset = httpx.get(f"{BASE_URL}/api/state", timeout=5.0).json()
    assert state_after_reset["engineering_standards"]["fy_mpa"] == 275.0

    # 3. Verify struct_ai_beam uses updated fc_mpa (35.0) and fy_mpa (275.0)
    beam_resp = httpx.post(
        f"{BASE_URL}/api/run",
        json={"project_id": "STD-BEAM-01", "mode": "struct_ai_beam"},
        timeout=5.0,
    )
    assert beam_resp.status_code == 200
    poll_until_stage("awaiting_approval", timeout=25.0)

    deliv = httpx.get(f"{BASE_URL}/api/deliverables/STD-BEAM-01", timeout=5.0).json()
    calc_md = deliv["calculation_sheet_md"] or ""
    assert "35.0 MPa" in calc_md
    assert "275.0 MPa" in calc_md




