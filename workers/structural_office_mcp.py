from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

import httpx
from fastmcp import FastMCP

HTTP_TIMEOUT_SEC = 60.0
BASE_DIR = Path(__file__).resolve().parent.parent

mcp = FastMCP("structural-office")


def _get_base_url() -> str:
    """Resolve Structural AI Office backend URL dynamically on every request."""
    return os.getenv("STRUCTURAL_OFFICE_URL", "http://127.0.0.1:8000").strip().rstrip("/")


def _get_build_dir() -> Path:
    data_dir = Path(os.getenv("BOTS_ROOM_DATA_DIR", str(BASE_DIR))).resolve()
    build_dir = data_dir / "02_build_line"
    build_dir.mkdir(parents=True, exist_ok=True)
    return build_dir


def _sanitize_id(value: str, label: str = "id") -> str:
    """Strictly validate project_id / job_id as a safe single-segment identifier."""
    raw = (value or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw or any(ch.isspace() for ch in raw):
        raise ValueError(f"Invalid {label}: '{value}'. Must be a single safe segment without slashes or '..'.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw):
        raise ValueError(f"Invalid {label}: '{value}'. Only letters, numbers, '-' and '_' are allowed.")
    return raw


def _summarize_analysis_state(ad: dict[str, Any]) -> dict[str, Any]:
    beams = ad.get("beam_designs") or []
    cols = ad.get("column_designs") or []
    ftgs = ad.get("footing_designs") or []
    comb_ftgs = ad.get("combined_footing_designs") or []
    drifts = ad.get("story_drifts") or []
    clashes = ad.get("footing_clashes") or []

    def _max_dcr(rows: list[dict[str, Any]]) -> float:
        vals = [float(r.get("governing_dcr", 0.0) or 0.0) for r in rows if isinstance(r, dict)]
        return round(max(vals), 3) if vals else 0.0

    failing_ids: list[str] = []
    for b in beams:
        if isinstance(b, dict) and b.get("status") == "FAIL":
            failing_ids.append(f"B-{b.get('member_id', '?')}")
    for c in cols:
        if isinstance(c, dict) and c.get("status") == "FAIL":
            failing_ids.append(f"C-{c.get('member_id', '?')}")
    for f in ftgs:
        if isinstance(f, dict) and f.get("status") == "FAIL":
            failing_ids.append(str(f.get("footing_tag") or f"F-{f.get('node_id', '?')}"))
    for d in drifts:
        if isinstance(d, dict) and d.get("status") == "FAIL":
            failing_ids.append(f"DRIFT-{d.get('floor_level') or d.get('story', '?')}")

    total_checked = len(beams) + len(cols) + len(ftgs) + len(drifts)
    failing_count = len(failing_ids)
    pass_rate = round(((total_checked - failing_count) / total_checked) * 100.0, 1) if total_checked else 100.0

    beam_dcr = _max_dcr(beams)
    col_dcr = _max_dcr(cols)
    ftg_dcr = _max_dcr(ftgs)
    gov_dcr = round(max(beam_dcr, col_dcr, ftg_dcr), 3)

    coverage = float(ad.get("footing_coverage_ratio", 0.0) or 0.0)
    return {
        "beam_count": len(beams),
        "column_count": len(cols),
        "footing_count": len(ftgs),
        "combined_footing_count": len(comb_ftgs),
        "governing_beam_dcr": beam_dcr,
        "governing_column_dcr": col_dcr,
        "governing_footing_dcr": ftg_dcr,
        "governing_dcr": gov_dcr,
        "total_checked": total_checked,
        "failing_count": failing_count,
        "failing_member_ids": failing_ids[:20],
        "pass_rate_pct": pass_rate,
        "footing_clash_count": len(clashes),
        "footing_coverage_ratio": round(coverage, 4),
    }


async def _request_json(
    method: str,
    path: str,
    json_body: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    url = f"{_get_base_url()}{path}"
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SEC) as client:
            resp = await client.request(method, url, json=json_body)
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"Structural AI Office backend unreachable at {_get_base_url()}. "
            f"Start the FastAPI backend on port 8000 or check STRUCTURAL_OFFICE_URL. ({exc})"
        ) from exc
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            f"Structural AI Office request timed out after {HTTP_TIMEOUT_SEC:.0f}s: {method} {url}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"HTTP transport error calling {method} {url}: {exc}") from exc

    if resp.status_code >= 400:
        detail = ""
        try:
            body = resp.json()
            detail = body.get("detail", str(body)) if isinstance(body, dict) else str(body)
        except Exception:
            detail = resp.text[:300]
        raise RuntimeError(f"Structural AI Office API error ({resp.status_code}) on {method} {path}: {detail}")

    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"data": data}
    except Exception as exc:
        raise RuntimeError(f"Invalid JSON response from {method} {path}: {exc}") from exc


@mcp.tool()
async def get_project_summary(project_id: str) -> dict[str, Any]:
    """Verify a Structural AI Office project exists and return a compact summary of levels, members, soil criteria, and design status."""
    pid = _sanitize_id(project_id, "project_id")
    proj = await _request_json("GET", f"/api/projects/{pid}")
    info = proj.get("project_info") or {}
    levels = proj.get("levels") or []
    sm = proj.get("structural_model") or {}
    nodes = sm.get("nodes") or []
    members = sm.get("members") or []
    ad = proj.get("analysis_design") or {}
    soil = proj.get("soil_investigation") or {}

    ad_summary = _summarize_analysis_state(ad) if ad.get("generated_at") else None
    return {
        "project_id": info.get("project_id", pid),
        "project_name": info.get("project_name", pid),
        "location": info.get("location", ""),
        "design_code": info.get("design_code", "NSCP 2015"),
        "levels_count": len(levels),
        "level_ids": [lv.get("id", "") for lv in levels if isinstance(lv, dict)],
        "nodes_count": len(nodes),
        "members_count": len(members),
        "beams_count": sum(1 for m in members if isinstance(m, dict) and m.get("member_type") != "column"),
        "columns_count": sum(1 for m in members if isinstance(m, dict) and m.get("member_type") == "column"),
        "foundation_system": proj.get("foundation_system", "isolated_combined"),
        "soil_investigation": {
            "allowable_bearing_kpa": soil.get("allowable_bearing_kpa", 150.0),
            "soil_unit_weight_kn_m3": soil.get("soil_unit_weight_kn_m3", 18.0),
            "embedment_depth_m": soil.get("embedment_depth_m", 1.5),
            "subgrade_modulus_ks_kn_m3": soil.get("subgrade_modulus_ks_kn_m3", 18000.0),
        },
        "has_analysis": bool(ad.get("generated_at")),
        "design_summary": ad_summary,
    }


@mcp.tool()
async def update_soil_and_foundation(
    project_id: str,
    qa_kpa: Optional[float] = None,
    gamma_s: Optional[float] = None,
    df_m: Optional[float] = None,
    foundation_system: Optional[str] = None,
) -> dict[str, Any]:
    """Update soil bearing/unit-weight/embedment or foundation system ('isolated_combined' or 'mat_raft') on the project."""
    pid = _sanitize_id(project_id, "project_id")
    proj = await _request_json("GET", f"/api/projects/{pid}")
    soil = dict(proj.get("soil_investigation") or {})

    if qa_kpa is not None:
        soil["allowable_bearing_kpa"] = float(qa_kpa)
    if gamma_s is not None:
        soil["soil_unit_weight_kn_m3"] = float(gamma_s)
    if df_m is not None:
        soil["embedment_depth_m"] = float(df_m)

    payload: dict[str, Any] = {"recalculate": True}
    if qa_kpa is not None or gamma_s is not None or df_m is not None:
        payload["soil_investigation"] = soil
    if foundation_system is not None:
        if foundation_system not in ("isolated_combined", "mat_raft"):
            raise ValueError("foundation_system must be 'isolated_combined' or 'mat_raft'.")
        payload["foundation_system"] = foundation_system

    ad = await _request_json("PUT", f"/api/projects/{pid}/design/soil-parameters", json_body=payload)
    summary = _summarize_analysis_state(ad)
    return {
        "project_id": pid,
        "updated_soil": {
            "allowable_bearing_kpa": soil.get("allowable_bearing_kpa", 150.0),
            "soil_unit_weight_kn_m3": soil.get("soil_unit_weight_kn_m3", 18.0),
            "embedment_depth_m": soil.get("embedment_depth_m", 1.5),
        },
        "foundation_system": foundation_system or proj.get("foundation_system", "isolated_combined"),
        **summary,
    }


@mcp.tool()
async def run_analysis_and_design(project_id: str) -> dict[str, Any]:
    """Run 3D DSM structural analysis and NSCP 2015 RC design, returning governing DCRs, failing counts, footing clashes, and coverage."""
    pid = _sanitize_id(project_id, "project_id")
    ad = await _request_json("POST", f"/api/projects/{pid}/design/run", json_body={})
    return {
        "project_id": pid,
        "source": ad.get("source", "internal_dsm"),
        **_summarize_analysis_state(ad),
    }


@mcp.tool()
async def auto_resolve_failures(project_id: str) -> dict[str, Any]:
    """Run the backend deterministic Auto-Resolve loop to fix failing RC members and return before/after pass rates."""
    pid = _sanitize_id(project_id, "project_id")
    before_proj = await _request_json("GET", f"/api/projects/{pid}")
    before_ad = before_proj.get("analysis_design") or {}
    before_sum = _summarize_analysis_state(before_ad)

    res = await _request_json("POST", f"/api/projects/{pid}/design/auto-resolve", json_body={})
    after_ad = res.get("analysis_design") or {}
    after_sum = _summarize_analysis_state(after_ad)

    return {
        "project_id": pid,
        "converged": bool(res.get("converged", after_sum["failing_count"] == 0)),
        "iterations_run": int(res.get("iterations_run", 1)),
        "before_failing_count": before_sum["failing_count"],
        "before_pass_rate_pct": before_sum["pass_rate_pct"],
        "after_failing_count": after_sum["failing_count"],
        "after_pass_rate_pct": after_sum["pass_rate_pct"],
        "governing_dcr": after_sum["governing_dcr"],
        "governing_beam_dcr": after_sum["governing_beam_dcr"],
        "governing_column_dcr": after_sum["governing_column_dcr"],
        "governing_footing_dcr": after_sum["governing_footing_dcr"],
        "footing_clash_count": after_sum["footing_clash_count"],
        "footing_coverage_ratio": after_sum["footing_coverage_ratio"],
    }


@mcp.tool()
async def merge_clashing_footings(project_id: str) -> dict[str, Any]:
    """Merge overlapping isolated pads into combined footings (or flag Mat Foundation if footing coverage exceeds 50%)."""
    pid = _sanitize_id(project_id, "project_id")
    proj = await _request_json("GET", f"/api/projects/{pid}")
    ad = proj.get("analysis_design") or {}
    coverage = float(ad.get("footing_coverage_ratio", 0.0) or 0.0)
    clashes = ad.get("footing_clashes") or []

    if coverage > 0.50:
        return {
            "project_id": pid,
            "action": "recommend_mat_foundation",
            "recommend_mat_foundation": True,
            "footing_coverage_ratio": round(coverage, 4),
            "remaining_clashes": len(clashes),
            "note": f"Footing coverage is {coverage * 100:.1f}% (> 50%); switch foundation_system to 'mat_raft'.",
        }

    if not clashes:
        return {
            "project_id": pid,
            "action": "no_clashes",
            "recommend_mat_foundation": False,
            "footing_coverage_ratio": round(coverage, 4),
            "remaining_clashes": 0,
            "combined_footing_count": len(ad.get("combined_footing_designs") or []),
        }

    updated_ad = await _request_json(
        "POST",
        f"/api/projects/{pid}/design/merge-footings",
        json_body={"merge_all_clashes": True},
    )
    summary = _summarize_analysis_state(updated_ad)
    return {
        "project_id": pid,
        "action": "merged_clashing_footings",
        "recommend_mat_foundation": summary["footing_coverage_ratio"] > 0.50,
        "remaining_clashes": summary["footing_clash_count"],
        "combined_footing_count": summary["combined_footing_count"],
        "footing_coverage_ratio": summary["footing_coverage_ratio"],
        "governing_footing_dcr": summary["governing_footing_dcr"],
    }


@mcp.tool()
async def export_obo_package(project_id: str, job_id: str) -> dict[str, Any]:
    """Download OBO PDF report, PNS 49 BOM CSV, and Module 07 CAD DXF into 02_build_line/ prefixed with {job_id}_."""
    pid = _sanitize_id(project_id, "project_id")
    jid = _sanitize_id(job_id, "job_id")
    build_dir = _get_build_dir()
    base_url = _get_base_url()

    targets = [
        (f"/api/projects/{pid}/reports/download/pdf", f"{jid}_OBO_Calculation_Report.pdf"),
        (f"/api/projects/{pid}/reports/download/bom-csv", f"{jid}_PNS49_BOM.csv"),
        (f"/api/projects/{pid}/cad/download/dxf", f"{jid}_Structural_Plans.dxf"),
    ]

    saved_files: list[str] = []
    warnings: list[str] = []

    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SEC) as client:
            for endpoint, filename in targets:
                dest = (build_dir / filename).resolve()
                if not dest.is_relative_to(build_dir.resolve()):
                    raise ValueError(f"Unsafe artifact filename: {filename}")
                resp = await client.get(f"{base_url}{endpoint}")
                if resp.status_code == 200 and resp.content:
                    dest.write_bytes(resp.content)
                    saved_files.append(filename)
                elif resp.status_code == 404:
                    warnings.append(f"Endpoint unavailable (404): {endpoint}")
                else:
                    warnings.append(f"Export failed ({resp.status_code}) on {endpoint}")
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"Structural AI Office backend unreachable at {base_url} during OBO package export. ({exc})"
        ) from exc
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"Export timed out after {HTTP_TIMEOUT_SEC:.0f}s at {base_url}.") from exc

    if not saved_files:
        raise RuntimeError(
            f"Failed to export any OBO/BOM/DXF artifacts for project '{pid}'. Details: {'; '.join(warnings)}"
        )

    return {
        "project_id": pid,
        "job_id": jid,
        "saved_files": saved_files,
        "warnings": warnings,
    }
