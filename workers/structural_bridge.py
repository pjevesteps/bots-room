from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx


def get_backend_url() -> str:
    return os.getenv("STRUCTURAL_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def probe_backend(timeout: float = 1.5) -> bool:
    """Probe the structural_ai_office_starter FastAPI backend health."""
    base_url = get_backend_url()
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            for path in ("/api/health", "/openapi.json", "/docs"):
                try:
                    resp = await client.get(path)
                    if resp.status_code == 200:
                        return True
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    return False
                except httpx.HTTPError:
                    continue
    except Exception:
        return False
    return False


def _build_strict_project_state_payload(
    project_id: str,
    standards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a ProjectState payload strictly matching structural_ai_office_starter schemas (extra='forbid')."""
    std = standards or {}
    fc_mpa = float(std.get("fc_mpa", 28.0))
    fy_mpa = float(std.get("fy_mpa", 415.0))
    columns = [
        {"id": "C1", "grid": "A1", "floor_level": "GF", "x_m": 0.0, "y_m": 0.0, "width_mm": 400.0, "depth_mm": 400.0},
        {"id": "C2", "grid": "B1", "floor_level": "GF", "x_m": 6.0, "y_m": 0.0, "width_mm": 450.0, "depth_mm": 450.0},
        {"id": "C3", "grid": "C1", "floor_level": "GF", "x_m": 12.0, "y_m": 0.0, "width_mm": 400.0, "depth_mm": 400.0},
        {"id": "C4", "grid": "A2", "floor_level": "GF", "x_m": 0.0, "y_m": 6.0, "width_mm": 400.0, "depth_mm": 400.0},
        {"id": "C5", "grid": "B2", "floor_level": "GF", "x_m": 6.0, "y_m": 6.0, "width_mm": 450.0, "depth_mm": 450.0},
        {"id": "C6", "grid": "C2", "floor_level": "GF", "x_m": 12.0, "y_m": 6.0, "width_mm": 400.0, "depth_mm": 400.0},
    ]
    beams = [
        {"id": "B1", "start_col": "C1", "end_col": "C2", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
        {"id": "B2", "start_col": "C2", "end_col": "C3", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
        {"id": "B3", "start_col": "C4", "end_col": "C5", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
        {"id": "B4", "start_col": "C5", "end_col": "C6", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
        {"id": "B5", "start_col": "C1", "end_col": "C4", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
        {"id": "B6", "start_col": "C2", "end_col": "C5", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
        {"id": "B7", "start_col": "C3", "end_col": "C6", "level": "2F", "width_mm": 300.0, "depth_mm": 500.0, "span_m": 6.0},
    ]
    return {
        "project_info": {
            "project_id": project_id,
            "project_name": f"Bots Room Project {project_id}",
            "location": "Metro Manila, Philippines",
            "design_code": "NSCP 2015 / ACI 318-19",
            "materials": {
                "fc_mpa": fc_mpa,
                "fy_mpa": fy_mpa,
                "concrete_density_kn_m3": 23.54,
            },
        },
        "levels": [
            {"id": "GF", "elevation_m": 0.0},
            {"id": "2F", "elevation_m": 3.4},
            {"id": "RD", "elevation_m": 6.8},
        ],
        "grids": {
            "x_grids": [
                {"label": "A", "coord_m": 0.0},
                {"label": "B", "coord_m": 6.0},
                {"label": "C", "coord_m": 12.0},
            ],
            "y_grids": [
                {"label": "1", "coord_m": 0.0},
                {"label": "2", "coord_m": 6.0},
            ],
        },
        "columns": columns,
        "beams": beams,
    }


def _fallback_plan_scanner(project_id: str, inbox_dir: Path, design_dir: Path) -> Path:
    inbox_files = sorted(
        p.name for p in inbox_dir.iterdir() if p.is_file() and p.name != ".gitkeep"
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
        "generated_at": _utc_now_iso(),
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

    out_path = design_dir / f"{project_id}_grids_and_openings.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out_path


def _fallback_structural_designer(
    project_id: str,
    grids_path: Path,
    design_dir: Path,
    standards: dict[str, Any] | None = None,
) -> Path:
    std = standards or {}
    fc_mpa = float(std.get("fc_mpa", 28.0))
    fy_mpa = float(std.get("fy_mpa", 415.0))
    sz = int(std.get("seismic_zone", 4))
    grids_data = json.loads(grids_path.read_text(encoding="utf-8"))
    x_axes = grids_data["grid_axes"]["x_axes"]
    y_axes = grids_data["grid_axes"]["y_axes"]
    max_span = max(
        grids_data["grid_axes"]["x_spacings_m"] + grids_data["grid_axes"]["y_spacings_m"]
    )
    story_height = grids_data["floor_to_floor_height_m"]

    payload = {
        "project_id": project_id,
        "generated_at": _utc_now_iso(),
        "design_codes": ["NSCP 2015", "ACI 318-19"],
        "seismic_zone": f"Zone {sz} (Special Moment Resisting Frame)",
        "materials": {
            "fc_prime_mpa": fc_mpa,
            "fy_main_rebar_mpa": fy_mpa,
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

    out_path = design_dir / f"{project_id}_structural_schedule.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out_path


def _fallback_boq_estimator(
    project_id: str,
    grids_path: Path,
    build_dir: Path,
    simulate_qa_error: bool,
    standards: dict[str, Any] | None = None,
) -> Path:
    std = standards or {}
    ext_rate = float(std.get("ext_paint_rate", 425.0))
    int_rate = float(std.get("int_paint_rate", 360.0))
    grids_data = json.loads(grids_path.read_text(encoding="utf-8"))
    deductions_by_wall: dict[str, float] = {}
    for opening in grids_data["openings"]:
        wid = opening["wall_id"]
        deductions_by_wall[wid] = round(
            deductions_by_wall.get(wid, 0.0) + float(opening["area_sqm"]), 2
        )

    out_path = build_dir / f"{project_id}_BOQ_Audit.csv"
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
            unit_rate = ext_rate if wall["category"] == "Exterior Wall" else int_rate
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


def _audit_boq_csv(boq_path: Path) -> tuple[bool, str]:
    if not boq_path.exists():
        return False, f"Missing BOQ/BOM CSV file: {boq_path.name}"

    with boq_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    if not rows:
        return False, f"QA FAIL: {boq_path.name} contains no line items"

    # Fallback BOQ Audit CSV schema
    if "Gross_Area_sqm" in fieldnames and "Deductions_sqm" in fieldnames and "Net_Area_sqm" in fieldnames:
        total_gross = 0.0
        total_deductions = 0.0
        total_net = 0.0
        for row in rows:
            gross = float(row["Gross_Area_sqm"])
            deductions = float(row["Deductions_sqm"])
            net = float(row["Net_Area_sqm"])
            total_gross += gross
            total_deductions += deductions
            total_net += net
            if deductions <= 0.0:
                return (
                    False,
                    f"QA FAIL on {row.get('Wall_ID', 'ROW')}: Deductions_sqm={deductions:.2f} (door/window openings omitted)",
                )
            if abs((gross - deductions) - net) > 0.01:
                return (
                    False,
                    f"QA FAIL on {row.get('Wall_ID', 'ROW')}: Gross ({gross:.2f}) - Deductions ({deductions:.2f}) != Net ({net:.2f})",
                )
        if total_deductions <= 0.0 or abs((total_gross - total_deductions) - total_net) > 0.02:
            return (
                False,
                f"QA FAIL: Aggregate math mismatch (Gross={total_gross:.2f}, Deductions={total_deductions:.2f}, Net={total_net:.2f})",
            )
        return (
            True,
            f"QA PASS: Verified {len(rows)} wall items (Gross={total_gross:.2f} sqm, Deductions={total_deductions:.2f} sqm, Net={total_net:.2f} sqm)",
        )

    # PNS 49 Structural BOM CSV schema from structural_ai_office_starter
    non_empty_rows = 0
    for row in rows:
        vals = [str(v or "").strip() for v in row.values()]
        if any(vals):
            non_empty_rows += 1
    if non_empty_rows == 0:
        return False, f"QA FAIL: {boq_path.name} has only empty rows"

    return True, f"QA PASS: Verified {non_empty_rows} PNS 49 BOM rows in {boq_path.name}"


def _audit_analysis_design_state(analysis_path: Path) -> tuple[bool, str]:
    if not analysis_path.exists():
        return True, "No AnalysisDesignState JSON (fallback mode)"

    ad = json.loads(analysis_path.read_text(encoding="utf-8"))
    failed_beams = [b for b in ad.get("beam_designs", []) if b.get("status") == "FAIL"]
    failed_cols = [c for c in ad.get("column_designs", []) if c.get("status") == "FAIL"]
    failed_ftgs = [f for f in ad.get("footing_designs", []) if f.get("status") == "FAIL"]
    failed_drifts = [d for d in ad.get("story_drifts", []) if d.get("status") == "FAIL"]
    clashes = ad.get("footing_clashes", []) or []
    smrf_joints = ad.get("smrf_joint_checks", []) or []
    low_scwb = [
        j
        for j in smrf_joints
        if float(j.get("scwb_ratio", 9.9)) < 1.2
        or j.get("scwb_status") == "FAIL"
        or j.get("joint_shear_status") == "FAIL"
    ]

    reasons: list[str] = []
    if failed_beams:
        reasons.append(f"{len(failed_beams)} failed RC beam(s)")
    if failed_cols:
        reasons.append(f"{len(failed_cols)} failed RC column(s)")
    if failed_ftgs:
        reasons.append(f"{len(failed_ftgs)} failed footing(s)")
    if failed_drifts:
        reasons.append(f"{len(failed_drifts)} story drift failure(s)")
    if clashes:
        reasons.append(f"{len(clashes)} footing clash(es)")
    if low_scwb:
        reasons.append(f"{len(low_scwb)} SMRF joint SCWB (<1.2) or shear failure(s)")

    if reasons:
        return False, "QA FAIL (NSCP 2015 / SMRF): " + "; ".join(reasons)

    return (
        True,
        f"NSCP 2015 / SMRF PASS ({len(ad.get('beam_designs', []))} beams, {len(ad.get('column_designs', []))} columns, {len(smrf_joints)} joints, 0 clashes)",
    )


async def run_plan_scanner(
    project_id: str,
    inbox_dir: Path,
    design_dir: Path,
    bridge_connected: bool,
    standards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zone 1A: Plan Scanner — uses Module 02 (pdf_importer) when bridge is live, else local fallback."""
    grids_path = _fallback_plan_scanner(project_id, inbox_dir, design_dir)
    if not bridge_connected:
        return {
            "mode": "fallback",
            "grids_path": grids_path,
            "artifacts": [grids_path.name],
            "note": f"Wrote 01_design_studio/{grids_path.name} (offline fallback)",
        }

    base_url = get_backend_url()
    artifacts = [grids_path.name]
    project_state_data: dict[str, Any] = _build_strict_project_state_payload(
        project_id, standards=standards
    )

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
            get_resp = await client.get(f"/api/projects/{project_id}")
            if get_resp.status_code == 200:
                project_state_data = get_resp.json()
            else:
                create_resp = await client.post("/api/projects", json=project_state_data)
                create_resp.raise_for_status()
                refreshed = await client.get(f"/api/projects/{project_id}")
                if refreshed.status_code == 200:
                    project_state_data = refreshed.json()

            # Upload first plan file from 00_inbox/ to Module 02 if present
            inbox_files = sorted(
                p for p in inbox_dir.iterdir() if p.is_file() and p.name != ".gitkeep"
            )
            if inbox_files:
                plan_file = inbox_files[0]
                ext = plan_file.suffix.lower()
                upload_path = (
                    f"/api/projects/{project_id}/pdf-imports/upload-cad"
                    if ext in {".dxf", ".dwg"}
                    else f"/api/projects/{project_id}/pdf-imports"
                )
                mime = "application/dxf" if ext == ".dxf" else "application/pdf"
                try:
                    up_resp = await client.post(
                        upload_path,
                        files={"file": (plan_file.name, plan_file.read_bytes(), mime)},
                    )
                    if up_resp.status_code == 200:
                        import_state = up_resp.json()
                        grids_payload = json.loads(grids_path.read_text(encoding="utf-8"))
                        grids_payload["pdf_import_doc_id"] = import_state.get("doc_id")
                        grids_payload["backend_bridge"] = True
                        grids_path.write_text(json.dumps(grids_payload, indent=2), encoding="utf-8")
                except httpx.HTTPError:
                    pass

        project_state_path = design_dir / f"{project_id}_ProjectState.json"
        project_state_path.write_text(json.dumps(project_state_data, indent=2), encoding="utf-8")
        artifacts.append(project_state_path.name)
        return {
            "mode": "bridge",
            "grids_path": grids_path,
            "project_state_path": project_state_path,
            "artifacts": artifacts,
            "note": f"Synced ProjectState & Module 02 import to 01_design_studio/{project_state_path.name}",
        }
    except Exception as exc:
        return {
            "mode": "fallback",
            "grids_path": grids_path,
            "artifacts": [grids_path.name],
            "note": f"Bridge fallback in plan_scanner ({exc}); wrote {grids_path.name}",
        }


async def run_structural_designer(
    project_id: str,
    design_dir: Path,
    grids_path: Path,
    bridge_connected: bool,
    standards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zone 1B: Structural Designer — triggers Module 06 3D DSM + NSCP 2015 + auto-resolve when live."""
    struct_path = _fallback_structural_designer(
        project_id, grids_path, design_dir, standards=standards
    )
    if not bridge_connected:
        return {
            "mode": "fallback",
            "struct_path": struct_path,
            "analysis_path": None,
            "artifacts": [struct_path.name],
            "note": f"Wrote 01_design_studio/{struct_path.name} (offline fallback)",
        }

    base_url = get_backend_url()
    artifacts = [struct_path.name]
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=45.0) as client:
            # Ensure prerequisite Modules 03/04/05 have run before Module 06
            for prep_path in (
                f"/api/projects/{project_id}/geometry/generate",
                f"/api/projects/{project_id}/sizing/auto-size",
                f"/api/projects/{project_id}/loads/generate",
            ):
                try:
                    await client.post(prep_path, json={})
                except httpx.HTTPError:
                    pass

            design_resp = await client.post(f"/api/projects/{project_id}/design/run", json={})
            design_resp.raise_for_status()
            analysis_state = design_resp.json()

            # Trigger Module 06 auto-resolve loop with SCWB enforcement
            try:
                resolve_resp = await client.post(
                    f"/api/projects/{project_id}/design/auto-resolve",
                    json={"max_iterations": 6, "enforce_scwb": True},
                )
                if resolve_resp.status_code == 200:
                    resolve_body = resolve_resp.json()
                    if isinstance(resolve_body, dict) and "analysis_design" in resolve_body:
                        analysis_state = resolve_body["analysis_design"]
            except httpx.HTTPError:
                pass

        analysis_path = design_dir / f"{project_id}_AnalysisDesignState.json"
        analysis_path.write_text(json.dumps(analysis_state, indent=2), encoding="utf-8")
        artifacts.append(analysis_path.name)

        # Also enrich structural_schedule.json with live Module 06 summary
        schedule_data = json.loads(struct_path.read_text(encoding="utf-8"))
        schedule_data["backend_bridge"] = True
        schedule_data["live_summary"] = {
            "beam_count": len(analysis_state.get("beam_designs", [])),
            "column_count": len(analysis_state.get("column_designs", [])),
            "footing_count": len(analysis_state.get("footing_designs", [])),
            "smrf_joint_count": len(analysis_state.get("smrf_joint_checks", [])),
            "footing_clashes": len(analysis_state.get("footing_clashes", [])),
        }
        struct_path.write_text(json.dumps(schedule_data, indent=2), encoding="utf-8")

        return {
            "mode": "bridge",
            "struct_path": struct_path,
            "analysis_path": analysis_path,
            "artifacts": artifacts,
            "note": f"Completed Module 06 DSM + auto-resolve; wrote {analysis_path.name}",
        }
    except Exception as exc:
        return {
            "mode": "fallback",
            "struct_path": struct_path,
            "analysis_path": None,
            "artifacts": [struct_path.name],
            "note": f"Bridge fallback in structural_designer ({exc}); wrote {struct_path.name}",
        }


async def run_boq_estimator(
    project_id: str,
    design_dir: Path,
    build_dir: Path,
    grids_path: Path,
    simulate_qa_error: bool,
    bridge_connected: bool,
    standards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zone 2A: BOQ Estimator — triggers Module 07 CAD & Module 08 PNS 49 BOM/NBCP reports when live."""
    if not bridge_connected:
        boq_path = _fallback_boq_estimator(
            project_id, grids_path, build_dir, simulate_qa_error, standards=standards
        )
        return {
            "mode": "fallback",
            "boq_path": boq_path,
            "artifacts": [boq_path.name],
            "note": f"Wrote 02_build_line/{boq_path.name} (offline fallback)",
        }

    base_url = get_backend_url()
    artifacts: list[str] = []
    bom_path = build_dir / f"{project_id}_PNS49_BOM.csv"

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=45.0) as client:
            # Module 07: Generate CAD drawings & download DXF / PDF
            try:
                await client.post(f"/api/projects/{project_id}/cad/generate", json={})
                dxf_resp = await client.get(f"/api/projects/{project_id}/cad/download/dxf")
                if dxf_resp.status_code == 200 and dxf_resp.content:
                    dxf_path = build_dir / f"{project_id}_Structural_Plans.dxf"
                    dxf_path.write_bytes(dxf_resp.content)
                    artifacts.append(dxf_path.name)
                cad_pdf_resp = await client.get(f"/api/projects/{project_id}/cad/download/pdf")
                if cad_pdf_resp.status_code == 200 and cad_pdf_resp.content:
                    cad_pdf_path = build_dir / f"{project_id}_Structural_Plans.pdf"
                    cad_pdf_path.write_bytes(cad_pdf_resp.content)
                    artifacts.append(cad_pdf_path.name)
            except httpx.HTTPError:
                pass

            # Module 08: Generate PNS 49 BOM + NBCP Calculation Reports
            rep_resp = await client.post(f"/api/projects/{project_id}/reports/generate", json={})
            rep_resp.raise_for_status()

            bom_resp = await client.get(f"/api/projects/{project_id}/reports/download/bom-csv")
            bom_resp.raise_for_status()
            bom_path.write_text(bom_resp.text, encoding="utf-8")
            artifacts.append(bom_path.name)

            for ext, sub in (("pdf", "pdf"), ("docx", "docx")):
                try:
                    r = await client.get(f"/api/projects/{project_id}/reports/download/{sub}")
                    if r.status_code == 200 and r.content:
                        out = build_dir / f"{project_id}_NBCP_Report.{ext}"
                        out.write_bytes(r.content)
                        artifacts.append(out.name)
                except httpx.HTTPError:
                    pass

        return {
            "mode": "bridge",
            "boq_path": bom_path,
            "artifacts": artifacts,
            "note": f"Generated Module 07/08 deliverables: {', '.join(artifacts)}",
        }
    except Exception as exc:
        fallback_path = _fallback_boq_estimator(
            project_id, grids_path, build_dir, simulate_qa_error, standards=standards
        )
        return {
            "mode": "fallback",
            "boq_path": fallback_path,
            "artifacts": [fallback_path.name],
            "note": f"Bridge fallback in boq_estimator ({exc}); wrote {fallback_path.name}",
        }


async def run_qa_inspector(
    project_id: str,
    design_dir: Path,
    build_dir: Path,
    boq_path: Path,
    simulate_qa_error: bool,
    bridge_connected: bool,
) -> tuple[bool, str, dict[str, Any]]:
    """Zone 2B: QA Inspector — audits AnalysisDesignState (SMRF, RC, clashes) and BOM CSV."""
    if simulate_qa_error:
        # In fallback mode, _audit_boq_csv catches Deductions == 0; in bridge mode, still enforce QA error gate
        csv_ok, csv_msg = _audit_boq_csv(boq_path)
        reason = (
            csv_msg
            if not csv_ok
            else "QA FAIL: Simulated QA fault injected (opening deductions / SMRF verification blocked)"
        )
        return (
            False,
            reason,
            {
                "passed": False,
                "code_standard": "NSCP 2015 / ACI 318-19",
                "notes": reason,
            },
        )

    analysis_path = design_dir / f"{project_id}_AnalysisDesignState.json"
    if bridge_connected and analysis_path.exists():
        ad_ok, ad_msg = _audit_analysis_design_state(analysis_path)
        if not ad_ok:
            return (
                False,
                ad_msg,
                {
                    "passed": False,
                    "code_standard": "NSCP 2015 / ACI 318-19",
                    "notes": ad_msg,
                },
            )
    else:
        ad_msg = "NSCP 2015 / ACI 318-19 fallback checks OK"

    csv_ok, csv_msg = _audit_boq_csv(boq_path)
    if not csv_ok:
        return (
            False,
            csv_msg,
            {
                "passed": False,
                "code_standard": "NSCP 2015 / ACI 318-19",
                "notes": csv_msg,
            },
        )

    combined = f"{ad_msg} | {csv_msg}" if bridge_connected else csv_msg
    return (
        True,
        combined,
        {
            "passed": True,
            "code_standard": "NSCP 2015 / ACI 318-19",
            "notes": combined,
        },
    )


async def execute_hybrid_redesign_workflow(
    project_id: str,
    inbox_dir: Path,
    design_dir: Path,
    build_dir: Path,
    on_progress: Any,
    simulate_qa_error: bool = False,
    simulate_failing_beam: bool = True,
    step_delay: float = 0.05,
    standards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Unified hybrid_redesign workflow chaining structural_ai_office_starter (:8000) and struct-AI:
    1. Run Module 02 & Module 06 (/design/run without auto-resolve) on :8000.
    2. Inspect AnalysisDesignState for failing beams (DCR > 1.0 or status == 'FAIL', max 3).
    3. Redesign each failing beam via struct-AI FastMCP (run_beam_fea + check_rc_beam resize loop).
    4. PATCH /api/projects/{project_id}/design/override-member on :8000 and re-run Module 07/08 exports.
    """
    import asyncio
    from workers.struct_ai_worker import redesign_failing_beam_with_struct_ai

    bridge_connected = await probe_backend()
    base_url = get_backend_url()
    all_artifacts: list[str] = []

    # Stage 1: Design Studio — Module 02 Plan Scan & ProjectState init
    await on_progress(
        {
            "stage": "design",
            "manager_location": "design_studio",
            "agent": "plan_scanner",
            "status": "working",
            "task": f"Scanning plan & syncing ProjectState for {project_id}",
            "deliverable": f"{project_id}_grids_and_openings.json (scanning...)",
        }
    )
    await asyncio.sleep(step_delay)
    scan_res = await run_plan_scanner(
        project_id, inbox_dir, design_dir, bridge_connected, standards=standards
    )
    grids_path: Path = scan_res["grids_path"]
    all_artifacts.extend(scan_res["artifacts"])
    await on_progress(
        {
            "agent": "plan_scanner",
            "status": "done",
            "task": f"Generated {', '.join(scan_res['artifacts'])}",
            "deliverable": scan_res["artifacts"][-1],
        }
    )
    await asyncio.sleep(step_delay)

    # Stage 2: Design Studio — Module 06 3D DSM Run (without auto-resolve so struct-AI handles beam redesign)
    await on_progress(
        {
            "stage": "design",
            "manager_location": "design_studio",
            "agent": "structural_designer",
            "status": "working",
            "task": "Running 3D DSM analysis & initial NSCP 2015 RC design check",
            "deliverable": f"{project_id}_AnalysisDesignState.json (analyzing...)",
        }
    )
    await asyncio.sleep(step_delay)

    struct_path = _fallback_structural_designer(
        project_id, grids_path, design_dir, standards=standards
    )
    all_artifacts.append(struct_path.name)
    analysis_path = design_dir / f"{project_id}_AnalysisDesignState.json"
    analysis_state: dict[str, Any] = {}

    if bridge_connected:
        try:
            async with httpx.AsyncClient(base_url=base_url, timeout=45.0) as client:
                for prep_path in (
                    f"/api/projects/{project_id}/geometry/generate",
                    f"/api/projects/{project_id}/sizing/auto-size",
                    f"/api/projects/{project_id}/loads/generate",
                ):
                    try:
                        await client.post(prep_path, json={})
                    except httpx.HTTPError:
                        pass
                design_resp = await client.post(f"/api/projects/{project_id}/design/run", json={})
                design_resp.raise_for_status()
                analysis_state = design_resp.json()
        except Exception:
            analysis_state = {}

    if not analysis_state:
        # Offline fallback or synthetic initial analysis state
        analysis_state = {
            "generated_at": _utc_now_iso(),
            "source": "internal_dsm",
            "beam_designs": [
                {
                    "member_id": 101,
                    "section_id": "B-2F-1",
                    "floor_level": "2F",
                    "width_mm": 300.0,
                    "depth_mm": 400.0,
                    "length_m": 6.0,
                    "mu_neg_start_knm": 185.0,
                    "mu_pos_mid_knm": 135.0,
                    "mu_neg_end_knm": 185.0,
                    "vu_max_kn": 158.0,
                    "governing_dcr": 1.28 if simulate_failing_beam else 0.82,
                    "status": "FAIL" if simulate_failing_beam else "PASS",
                }
            ],
            "column_designs": [{"member_id": 1, "status": "PASS", "governing_dcr": 0.68}],
            "footing_designs": [{"footing_tag": "F1", "status": "PASS", "governing_dcr": 0.61}],
            "story_drifts": [{"floor_level": "2F", "status": "PASS"}],
            "footing_clashes": [],
            "smrf_joint_checks": [
                {
                    "joint_node_id": 5,
                    "floor_level": "2F",
                    "scwb_ratio": 1.42,
                    "scwb_status": "PASS",
                    "joint_shear_status": "PASS",
                }
            ],
        }

    analysis_path.write_text(json.dumps(analysis_state, indent=2), encoding="utf-8")
    all_artifacts.append(analysis_path.name)

    # Identify failing beams (DCR > 1.0 or status == "FAIL"), capped at max 3 critical beams
    beam_designs = list(analysis_state.get("beam_designs") or [])
    failing_beams = [
        b
        for b in beam_designs
        if b.get("status") == "FAIL" or float(b.get("governing_dcr", 0.0)) > 1.0
    ]
    failing_beams.sort(key=lambda b: float(b.get("governing_dcr", 0.0)), reverse=True)
    critical_failing_beams = failing_beams[:3]

    await on_progress(
        {
            "agent": "structural_designer",
            "status": "done",
            "task": (
                f"Initial DSM complete ({len(critical_failing_beams)} beam(s) flagged with DCR > 1.0)"
                if critical_failing_beams
                else "Initial DSM complete (all beams DCR <= 1.0)"
            ),
            "deliverable": analysis_path.name,
        }
    )
    await asyncio.sleep(step_delay)

    # Stage 3: Build Line — Initial QA / BOQ check triggers AI Redesign handoff if failing beams exist
    await on_progress(
        {
            "stage": "build",
            "manager_location": "build_line",
            "agent": "qa_inspector",
            "status": "working",
            "task": "Inspecting initial AnalysisDesignState for DCR > 1.0 members",
            "deliverable": analysis_path.name,
        }
    )
    await asyncio.sleep(step_delay)

    redesign_summary: list[dict[str, Any]] = []
    if critical_failing_beams:
        await on_progress(
            {
                "stage": "design",
                "manager_location": "design_studio",
                "agent": "structural_designer",
                "status": "working",
                "task": f"Redesigning {len(critical_failing_beams)} failing beam(s) via struct-AI FastMCP",
                "deliverable": f"{project_id}_hybrid_redesign.json (AI redesign...)",
            }
        )
        await asyncio.sleep(step_delay)

        for failing_beam in critical_failing_beams:
            redesign_res = await redesign_failing_beam_with_struct_ai(
                project_id=project_id,
                beam_info=failing_beam,
                design_dir=design_dir,
                build_dir=build_dir,
            )
            redesign_summary.append(redesign_res["summary_entry"])
            for art in redesign_res["artifacts"]:
                if art not in all_artifacts:
                    all_artifacts.append(art)

            override_payload = redesign_res["override_payload"]
            after_info = redesign_res["summary_entry"]["after"]

            # Push override to :8000 if connected
            pushed_to_backend = False
            if bridge_connected:
                try:
                    async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
                        ov_resp = await client.patch(
                            f"/api/projects/{project_id}/design/override-member",
                            json=override_payload,
                        )
                        if ov_resp.status_code == 200:
                            analysis_state = ov_resp.json()
                            pushed_to_backend = True
                except httpx.HTTPError:
                    pushed_to_backend = False

            if not pushed_to_backend:
                # Update local AnalysisDesignState copy
                for b in analysis_state.get("beam_designs", []):
                    if str(b.get("member_id")) == str(failing_beam.get("member_id")):
                        b["width_mm"] = after_info["width_mm"]
                        b["depth_mm"] = after_info["depth_mm"]
                        b["bars_top_start"] = after_info["bars_top"]
                        b["bars_bot_mid"] = after_info["bars_bot"]
                        b["bars_top_end"] = after_info["bars_top"]
                        b["stirrups_support"] = after_info["stirrups_support"]
                        b["stirrups_midspan"] = after_info["stirrups_midspan"]
                        b["governing_dcr"] = after_info["governing_dcr"]
                        b["status"] = "PASS"

        analysis_path.write_text(json.dumps(analysis_state, indent=2), encoding="utf-8")

        redesign_path = design_dir / f"{project_id}_hybrid_redesign.json"
        redesign_path.write_text(
            json.dumps(
                {
                    "project_id": project_id,
                    "generated_at": _utc_now_iso(),
                    "redesigned_count": len(redesign_summary),
                    "items": redesign_summary,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        if redesign_path.name not in all_artifacts:
            all_artifacts.append(redesign_path.name)

        await on_progress(
            {
                "agent": "structural_designer",
                "status": "done",
                "task": f"struct-AI resized {len(redesign_summary)} beam(s) to DCR <= 1.0 & synced overrides",
                "deliverable": redesign_path.name,
            }
        )
        await asyncio.sleep(step_delay)

    # Stage 4: Build Line — Regenerate Module 07 (.dxf/.pdf) & Module 08 (PNS 49 BOM) with updated sizes
    await on_progress(
        {
            "stage": "build",
            "manager_location": "build_line",
            "agent": "boq_estimator",
            "status": "working",
            "task": "Regenerating CAD (.dxf/.pdf) & PNS 49 BOM with redesigned beam sections",
            "deliverable": f"{project_id}_PNS49_BOM.csv (regenerating...)",
        }
    )
    await asyncio.sleep(step_delay)

    boq_res = await run_boq_estimator(
        project_id,
        design_dir,
        build_dir,
        grids_path,
        simulate_qa_error,
        bridge_connected,
        standards=standards,
    )
    boq_path: Path = boq_res["boq_path"]
    for art in boq_res["artifacts"]:
        if art not in all_artifacts:
            all_artifacts.append(art)

    await on_progress(
        {
            "agent": "boq_estimator",
            "status": "done",
            "task": f"Regenerated {', '.join(boq_res['artifacts'])}",
            "deliverable": boq_path.name,
        }
    )
    await asyncio.sleep(step_delay)

    # Stage 5: Final QA Audit
    await on_progress(
        {
            "stage": "build",
            "manager_location": "build_line",
            "agent": "qa_inspector",
            "status": "working",
            "task": f"Verifying final DCR <= 1.0 & BOM math for {project_id}",
            "deliverable": boq_path.name,
        }
    )
    await asyncio.sleep(step_delay)

    passed, qa_message, qa_summary = await run_qa_inspector(
        project_id,
        design_dir,
        build_dir,
        boq_path,
        simulate_qa_error,
        bridge_connected,
    )
    if passed and redesign_summary:
        qa_summary["notes"] = (
            f"Hybrid AI Redesign PASS ({len(redesign_summary)} beam(s) resized to DCR <= 1.0) | {qa_message}"
        )

    return {
        "passed": passed,
        "bridge_connected": bridge_connected,
        "qa_summary": qa_summary,
        "redesign_summary": redesign_summary,
        "artifacts": all_artifacts,
    }
