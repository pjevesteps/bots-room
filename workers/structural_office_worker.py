from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

MAX_ITERATIONS = 6
TOTAL_TIMEOUT_SEC = 120.0

DEFAULT_BUILDING_PROMPT = (
    "Run full 3D DSM structural analysis and NSCP 2015 RC design, auto-resolve any failing "
    "members, merge clashing footings, and export the NBCP 302-5 OBO calculation package."
)

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _extract_mcp_payload(tool_result: Any) -> dict[str, Any]:
    """Normalize FastMCP CallToolResult or plain dict into a Python dict."""
    if isinstance(tool_result, dict):
        return tool_result
    data = getattr(tool_result, "data", None)
    if isinstance(data, dict):
        return data
    content = getattr(tool_result, "content", None)
    if isinstance(content, list):
        for item in content:
            txt = getattr(item, "text", None)
            if isinstance(txt, str):
                try:
                    parsed = json.loads(txt)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return {"raw": str(tool_result)}


def _parse_soil_updates_from_prompt(prompt: str) -> dict[str, Any]:
    """Detect optional soil/foundation overrides in the user prompt (qa, gamma_s, df, mat/raft)."""
    text = prompt or ""
    updates: dict[str, Any] = {}

    qa_m = re.search(r"\b(?:qa|q_a|bearing)\s*[:=]\s*(\d+(?:\.\d+)?)\s*(?:kpa)?", text, re.IGNORECASE)
    if qa_m:
        updates["qa_kpa"] = float(qa_m.group(1))

    gs_m = re.search(r"\b(?:gamma_s|unit[_\s]?weight)\s*[:=]\s*(\d+(?:\.\d+)?)", text, re.IGNORECASE)
    if gs_m:
        updates["gamma_s"] = float(gs_m.group(1))

    df_m = re.search(r"\b(?:df|embedment)\s*[:=]\s*(\d+(?:\.\d+)?)\s*m?\b", text, re.IGNORECASE)
    if df_m:
        updates["df_m"] = float(df_m.group(1))

    if re.search(r"\b(?:mat\s+foundation|raft\s+foundation|mat_raft)\b", text, re.IGNORECASE):
        updates["foundation_system"] = "mat_raft"
    elif re.search(r"\bisolated_combined\b", text, re.IGNORECASE):
        updates["foundation_system"] = "isolated_combined"

    return updates


def _import_office_mcp() -> tuple[Any, Any]:
    from fastmcp import Client
    from workers.structural_office_mcp import mcp as office_mcp

    return Client, office_mcp


async def _run_genai_building_loop(
    mcp_client: Any,
    project_id: str,
    job_id: str,
    prompt: str,
    on_progress: ProgressCallback,
) -> dict[str, Any]:
    """Controlled Gemini + FastMCP tool-dispatch loop (max 6 iterations)."""
    from google import genai
    from google.genai import types

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    client = genai.Client(api_key=api_key)
    model_name = os.getenv("STRUCT_AI_GEMINI_MODEL", "gemini-2.5-flash")

    mcp_tools = await mcp_client.list_tools()
    tool_decls = []
    for tool in mcp_tools:
        schema = getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}}
        tool_decls.append(
            types.FunctionDeclaration(
                name=tool.name,
                description=getattr(tool, "description", "") or tool.name,
                parameters_json_schema=schema,
            )
        )

    config = types.GenerateContentConfig(
        system_instruction=(
            f"You are the Building AI Structural Engineer supervising project_id='{project_id}' "
            f"(job_id='{job_id}') in Structural AI Office (NSCP 2015 / NBCP 302-5). "
            "Follow this sequence: (1) get_project_summary, (2) update_soil_and_foundation ONLY if requested, "
            "(3) run_analysis_and_design, (4) auto_resolve_failures if failing_count > 0, "
            "(5) merge_clashing_footings if footing_clash_count > 0, and "
            f"(6) export_obo_package(project_id='{project_id}', job_id='{job_id}'). "
            "Never iterate over individual members manually."
        ),
        tools=[types.Tool(function_declarations=tool_decls)],
        temperature=0.1,
    )

    contents: list[Any] = [f"Project ID: {project_id}\nRequest: {prompt}"]
    state_bag: dict[str, Any] = {
        "project_summary": {},
        "soil_update": None,
        "analysis_summary": {},
        "auto_resolve": None,
        "footing_merge": None,
        "export_result": {},
    }

    for _iteration in range(MAX_ITERATIONS):
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=model_name,
            contents=contents,
            config=config,
        )
        fn_calls = getattr(response, "function_calls", None) or []
        if not fn_calls:
            break

        if response.candidates and response.candidates[0].content:
            contents.append(response.candidates[0].content)

        tool_response_parts = []
        for call in fn_calls:
            tool_name = call.name
            args = dict(call.args or {})
            args["project_id"] = project_id
            if tool_name == "export_obo_package":
                args["job_id"] = job_id

            if tool_name in ("get_project_summary", "update_soil_and_foundation"):
                await on_progress(
                    {
                        "stage": "design",
                        "manager_location": "design_studio",
                        "agent": "plan_scanner",
                        "status": "working",
                        "task": f"Executing {tool_name} ({project_id})",
                        "deliverable": f"{job_id}_building_summary.json (loading...)",
                    }
                )
            elif tool_name == "run_analysis_and_design":
                await on_progress(
                    {
                        "stage": "design",
                        "manager_location": "design_studio",
                        "agent": "structural_designer",
                        "status": "working",
                        "task": f"Running 3D DSM & NSCP 2015 RC design ({project_id})",
                        "deliverable": f"{job_id}_building_summary.json (solving...)",
                    }
                )
            elif tool_name in ("auto_resolve_failures", "merge_clashing_footings", "export_obo_package"):
                await on_progress(
                    {
                        "stage": "build",
                        "manager_location": "build_line",
                        "agent": "boq_estimator",
                        "status": "working",
                        "task": f"Executing {tool_name} ({project_id})",
                        "deliverable": f"{job_id}_OBO_Calculation_Report.pdf (building...)",
                    }
                )

            raw_res = await mcp_client.call_tool(tool_name, args)
            parsed = _extract_mcp_payload(raw_res)

            if tool_name == "get_project_summary":
                state_bag["project_summary"] = parsed
                await on_progress({"agent": "plan_scanner", "status": "done", "task": f"Loaded {project_id}"})
            elif tool_name == "update_soil_and_foundation":
                state_bag["soil_update"] = parsed
                await on_progress({"agent": "plan_scanner", "status": "done", "task": f"Updated soil/foundation ({project_id})"})
            elif tool_name == "run_analysis_and_design":
                state_bag["analysis_summary"] = parsed
                await on_progress(
                    {
                        "agent": "structural_designer",
                        "status": "done",
                        "task": f"DSM & RC design complete (DCR={parsed.get('governing_dcr', 0):.2f})",
                    }
                )
            elif tool_name == "auto_resolve_failures":
                state_bag["auto_resolve"] = parsed
                await on_progress(
                    {
                        "agent": "boq_estimator",
                        "status": "done",
                        "task": f"Auto-Resolve pass rate: {parsed.get('after_pass_rate_pct', 100)}%",
                    }
                )
            elif tool_name == "merge_clashing_footings":
                state_bag["footing_merge"] = parsed
                await on_progress(
                    {
                        "agent": "boq_estimator",
                        "status": "done",
                        "task": f"Footings resolved ({parsed.get('remaining_clashes', 0)} clashes remaining)",
                    }
                )
            elif tool_name == "export_obo_package":
                state_bag["export_result"] = parsed
                await on_progress(
                    {
                        "agent": "boq_estimator",
                        "status": "done",
                        "task": f"Exported {len(parsed.get('saved_files') or [])} OBO/BOM/DXF files",
                    }
                )

            tool_response_parts.append(
                types.Part.from_function_response(name=tool_name, response={"result": parsed})
            )

        contents.append(types.Content(role="user", parts=tool_response_parts))

    # Guarantee OBO export ran even if LLM stopped early
    if not (state_bag["export_result"].get("saved_files")):
        state_bag["export_result"] = _extract_mcp_payload(
            await mcp_client.call_tool("export_obo_package", {"project_id": project_id, "job_id": job_id})
        )
    return state_bag


async def _run_deterministic_building_loop(
    mcp_client: Any,
    project_id: str,
    job_id: str,
    prompt: str,
    on_progress: ProgressCallback,
    step_delay: float = 0.05,
) -> dict[str, Any]:
    """Deterministic FastMCP workflow when GEMINI_API_KEY is unset or disabled."""
    state_bag: dict[str, Any] = {
        "project_summary": {},
        "soil_update": None,
        "analysis_summary": {},
        "auto_resolve": None,
        "footing_merge": None,
        "export_result": {},
    }

    # 1. Design Studio: Project summary & optional soil/foundation update
    await on_progress(
        {
            "stage": "design",
            "manager_location": "design_studio",
            "agent": "plan_scanner",
            "status": "working",
            "task": f"Loading project {project_id} from Structural AI Office",
            "deliverable": f"{job_id}_building_summary.json (loading...)",
        }
    )
    await asyncio.sleep(step_delay)
    summary = _extract_mcp_payload(
        await mcp_client.call_tool("get_project_summary", {"project_id": project_id})
    )
    state_bag["project_summary"] = summary

    soil_updates = _parse_soil_updates_from_prompt(prompt)
    if soil_updates:
        soil_res = _extract_mcp_payload(
            await mcp_client.call_tool(
                "update_soil_and_foundation",
                {"project_id": project_id, **soil_updates},
            )
        )
        state_bag["soil_update"] = soil_res

    await on_progress(
        {
            "agent": "plan_scanner",
            "status": "done",
            "task": (
                f"Loaded {summary.get('project_name', project_id)} "
                f"({summary.get('levels_count', 0)} levels, {summary.get('members_count', 0)} members)"
            ),
            "deliverable": f"{job_id}_building_summary.json",
        }
    )
    await asyncio.sleep(step_delay)

    # 2. Design Studio: 3D DSM + NSCP 2015 RC Design
    await on_progress(
        {
            "stage": "design",
            "manager_location": "design_studio",
            "agent": "structural_designer",
            "status": "working",
            "task": f"Running 3D DSM & NSCP 2015 RC design ({project_id})",
            "deliverable": f"{job_id}_building_summary.json (solving...)",
        }
    )
    await asyncio.sleep(step_delay)
    analysis = _extract_mcp_payload(
        await mcp_client.call_tool("run_analysis_and_design", {"project_id": project_id})
    )
    state_bag["analysis_summary"] = analysis
    await on_progress(
        {
            "agent": "structural_designer",
            "status": "done",
            "task": (
                f"Initial DSM complete: gov DCR={analysis.get('governing_dcr', 0):.2f}, "
                f"failures={analysis.get('failing_count', 0)}, clashes={analysis.get('footing_clash_count', 0)}"
            ),
            "deliverable": f"{job_id}_building_summary.json",
        }
    )
    await asyncio.sleep(step_delay)

    # 3. Build Line: Auto-Resolve if failures > 0, Merge Footings if clashes > 0, Export OBO Package
    current_clashes = int(analysis.get("footing_clash_count", 0) or 0)
    if int(analysis.get("failing_count", 0) or 0) > 0:
        await on_progress(
            {
                "stage": "build",
                "manager_location": "build_line",
                "agent": "boq_estimator",
                "status": "working",
                "task": f"Running deterministic Auto-Resolve ({analysis.get('failing_count')} failing)",
                "deliverable": f"{job_id}_building_summary.json (auto-resolving...)",
            }
        )
        await asyncio.sleep(step_delay)
        auto_res = _extract_mcp_payload(
            await mcp_client.call_tool("auto_resolve_failures", {"project_id": project_id})
        )
        state_bag["auto_resolve"] = auto_res
        current_clashes = int(auto_res.get("footing_clash_count", current_clashes) or 0)
        await on_progress(
            {
                "agent": "boq_estimator",
                "status": "done",
                "task": (
                    f"Auto-Resolve: {auto_res.get('before_pass_rate_pct', 0)}% → "
                    f"{auto_res.get('after_pass_rate_pct', 100)}% pass rate"
                ),
            }
        )
        await asyncio.sleep(step_delay)

    if current_clashes > 0:
        await on_progress(
            {
                "stage": "build",
                "manager_location": "build_line",
                "agent": "boq_estimator",
                "status": "working",
                "task": f"Merging {current_clashes} clashing footing pair(s)",
                "deliverable": f"{job_id}_building_summary.json (merging footings...)",
            }
        )
        await asyncio.sleep(step_delay)
        merge_res = _extract_mcp_payload(
            await mcp_client.call_tool("merge_clashing_footings", {"project_id": project_id})
        )
        state_bag["footing_merge"] = merge_res
        await on_progress(
            {
                "agent": "boq_estimator",
                "status": "done",
                "task": f"Footing resolution: {merge_res.get('remaining_clashes', 0)} clashes remaining",
            }
        )
        await asyncio.sleep(step_delay)

    await on_progress(
        {
            "stage": "build",
            "manager_location": "build_line",
            "agent": "boq_estimator",
            "status": "working",
            "task": f"Exporting NBCP 302-5 OBO PDF, PNS 49 BOM & CAD DXF ({project_id})",
            "deliverable": f"{job_id}_OBO_Calculation_Report.pdf (exporting...)",
        }
    )
    await asyncio.sleep(step_delay)
    export_res = _extract_mcp_payload(
        await mcp_client.call_tool(
            "export_obo_package",
            {"project_id": project_id, "job_id": job_id},
        )
    )
    state_bag["export_result"] = export_res
    saved_files = export_res.get("saved_files") or []
    await on_progress(
        {
            "agent": "boq_estimator",
            "status": "done",
            "task": f"Exported {len(saved_files)} file(s): {', '.join(saved_files)}",
            "deliverable": saved_files[0] if saved_files else f"{job_id}_building_summary.json",
        }
    )
    return state_bag


async def execute_structural_office_workflow(
    project_id: str,
    job_id: str,
    prompt: str,
    design_dir: Path,
    build_dir: Path,
    on_progress: ProgressCallback,
    simulate_qa_error: bool = False,
    step_delay: float = 0.05,
) -> dict[str, Any]:
    """
    Execute the Building AI Agent workflow against Structural AI Office via FastMCP,
    writing {job_id}_building_summary.json into 01_design_studio/ and OBO/BOM/DXF files
    into 02_build_line/.
    """
    Client, office_mcp = await asyncio.to_thread(_import_office_mcp)
    effective_prompt = (prompt or "").strip() or DEFAULT_BUILDING_PROMPT

    async def _run_inner() -> dict[str, Any]:
        use_genai = bool(
            (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
            and os.getenv("STRUCT_AI_DISABLE_GENAI", "").lower() not in ("1", "true", "yes")
        )
        async with Client(office_mcp) as mcp_client:
            if use_genai:
                try:
                    return await _run_genai_building_loop(
                        mcp_client, project_id, job_id, effective_prompt, on_progress
                    )
                except Exception:
                    pass
            return await _run_deterministic_building_loop(
                mcp_client, project_id, job_id, effective_prompt, on_progress, step_delay=step_delay
            )

    bag = await asyncio.wait_for(_run_inner(), timeout=TOTAL_TIMEOUT_SEC)

    # Persist concise building summary into 01_design_studio/{job_id}_building_summary.json
    design_dir.mkdir(parents=True, exist_ok=True)
    summary_filename = f"{job_id}_building_summary.json"
    summary_path = design_dir / summary_filename

    analysis = bag.get("analysis_summary") or {}
    auto_res = bag.get("auto_resolve")
    merge_res = bag.get("footing_merge")
    export_res = bag.get("export_result") or {}
    saved_files = list(export_res.get("saved_files") or [])

    final_dcr = (
        auto_res.get("governing_dcr")
        if isinstance(auto_res, dict) and auto_res.get("governing_dcr") is not None
        else analysis.get("governing_dcr", 0.0)
    )
    final_pass_rate = (
        auto_res.get("after_pass_rate_pct")
        if isinstance(auto_res, dict) and auto_res.get("after_pass_rate_pct") is not None
        else analysis.get("pass_rate_pct", 100.0)
    )
    final_failing = (
        int(auto_res.get("after_failing_count", 0))
        if isinstance(auto_res, dict)
        else int(analysis.get("failing_count", 0) or 0)
    )
    final_clashes = (
        int(merge_res.get("remaining_clashes", 0))
        if isinstance(merge_res, dict)
        else int(
            (auto_res.get("footing_clash_count") if isinstance(auto_res, dict) else None)
            or analysis.get("footing_clash_count", 0)
            or 0
        )
    )

    building_summary = {
        "project_id": project_id,
        "job_id": job_id,
        "prompt": effective_prompt,
        "project_summary": bag.get("project_summary") or {},
        "soil_update": bag.get("soil_update"),
        "initial_analysis": analysis,
        "auto_resolve": auto_res,
        "footing_merge": merge_res,
        "final_metrics": {
            "governing_dcr": final_dcr,
            "pass_rate_pct": final_pass_rate,
            "failing_count": final_failing,
            "remaining_clashes": final_clashes,
        },
        "exported_files": saved_files,
    }
    summary_path.write_text(json.dumps(building_summary, indent=2), encoding="utf-8")

    # QA verification in Build Line
    await on_progress(
        {
            "stage": "build",
            "manager_location": "build_line",
            "agent": "qa_inspector",
            "status": "working",
            "task": f"Auditing NSCP 2015 DCRs, clashes & OBO exports ({project_id})",
            "deliverable": f"{summary_filename} (QA audit...)",
        }
    )
    await asyncio.sleep(step_delay)

    passed = (not simulate_qa_error) and final_failing == 0 and len(saved_files) > 0
    if passed:
        qa_notes = (
            f"Building AI PASS ({project_id}): gov DCR={final_dcr:.2f}, "
            f"pass rate={final_pass_rate:.1f}%, clashes={final_clashes}, "
            f"exports={', '.join(saved_files)}"
        )
    else:
        qa_notes = (
            "QA FAIL: Simulated QA fault injected on Building AI run"
            if simulate_qa_error
            else f"QA FAIL ({project_id}): {final_failing} failing member(s), {len(saved_files)} exported file(s)"
        )

    artifacts = [summary_filename] + saved_files
    return {
        "passed": passed,
        "qa_summary": {
            "passed": passed,
            "code_standard": "NSCP 2015 / NBCP 302-5 (Structural AI Office FastMCP)",
            "notes": qa_notes,
        },
        "artifacts": artifacts,
        "building_summary": building_summary,
    }
