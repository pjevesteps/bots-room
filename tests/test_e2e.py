from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_URL = "http://127.0.0.1:8765"


def poll_until_stage(target_stage: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] = {}
    with httpx.Client(base_url=BASE_URL, timeout=5.0) as client:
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


@pytest.fixture(scope="session")
def server_data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    data_dir = tmp_path_factory.mktemp("bots_room_e2e")
    env = os.environ.copy()
    env["BOTS_ROOM_DATA_DIR"] = str(data_dir)
    env["PIPELINE_STEP_DELAY"] = "0.05"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "server:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8765",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    deadline = time.monotonic() + 15.0
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn exited prematurely with code {proc.returncode}")
        try:
            resp = httpx.get(f"{BASE_URL}/api/state", timeout=1.0)
            if resp.status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.1)

    if not ready:
        proc.terminate()
        proc.wait(timeout=5)
        raise RuntimeError("Timed out waiting for uvicorn server on 127.0.0.1:8765")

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
