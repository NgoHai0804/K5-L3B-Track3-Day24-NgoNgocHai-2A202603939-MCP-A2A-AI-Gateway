"""Bonus 1 · MCP Apps: `case-review`, a human review screen for agent results.

This is a *separate* MCP server from the Evidence Gateway. It only **reads**
``outputs/`` and ``traces/`` and never calls the gateway or creates ``ev_...``.

Run (stdio):   python -m advanced.mcp_apps.case_review
Or build in-process for a host:  from advanced.mcp_apps.case_review import build_server
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
DEFAULT_ROOT = Path(__file__).resolve().parents[2]
REVIEW_HTML = Path(__file__).with_name("review.html").read_text(encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _require_case_id(case_id: Any) -> str:
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError(f"invalid case_id: {case_id!r}")
    return case_id


def _require_reason(reason_code: Any) -> str:
    if not isinstance(reason_code, str) or not REASON_PATTERN.fullmatch(reason_code):
        raise ValueError(f"invalid reason_code: {reason_code!r}")
    return reason_code


def _read_trace(traces_path: Path) -> list[dict[str, Any]]:
    if not traces_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in traces_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events


def review_case_data(root: Path, case_id: str) -> dict[str, Any]:
    """Compute the review payload for one case (shared by the tool and tests)."""
    case_id = _require_case_id(case_id)
    output_path = root / "outputs" / f"{case_id}.json"
    if not output_path.is_file():
        raise ValueError(f"no output for case {case_id}")
    output = _read_json(output_path)
    trace = [e for e in _read_trace(root / "traces" / "trace.jsonl")
             if e.get("case_id") == case_id]

    consumed: dict[str, str] = {}
    timeline: list[dict[str, Any]] = []
    for event in trace:
        timeline.append({
            "actor": event.get("actor"),
            "event_type": event.get("event_type"),
            "decision_code": event.get("decision_code"),
            "occurred_at": event.get("occurred_at"),
        })
        if event.get("event_type") == "tool_result_consumed":
            for ref in event.get("evidence_refs", []) or []:
                consumed.setdefault(ref, event.get("actor") or "unknown")

    refs = output.get("evidence_refs", [])
    evidence_refs = [{"evidence_ref": ref, "consumed_by": consumed.get(ref)} for ref in refs]
    orphan = [ref for ref in refs if ref not in consumed]

    return {
        "case_id": case_id,
        "assessment": output.get("assessment", {}),
        "financial_resolution": output.get("financial_resolution", {}),
        "responsible_parties": output.get("root_cause_analysis", {}).get("responsible_parties",
                                                                         []),
        "data_conflicts": output.get("data_conflicts", []),
        "timeline": timeline,
        "evidence_refs": evidence_refs,
        "orphan_evidence_refs": orphan,
    }


def flag_case_data(root: Path, case_id: str, reason_code: str) -> dict[str, Any]:
    """Idempotently append a (case_id, reason_code) flag; never touches outputs/."""
    case_id = _require_case_id(case_id)
    reason_code = _require_reason(reason_code)
    flags_path = root / "review" / "flags.jsonl"
    flags_path.parent.mkdir(parents=True, exist_ok=True)
    existing: set[tuple[str, str]] = set()
    if flags_path.is_file():
        for line in flags_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                existing.add((item.get("case_id"), item.get("reason_code")))
    duplicate = (case_id, reason_code) in existing
    if not duplicate:
        record = {
            "case_id": case_id,
            "reason_code": reason_code,
            "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        with flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"case_id": case_id, "reason_code": reason_code, "duplicate": duplicate}


def list_flagged_data(root: Path) -> list[dict[str, Any]]:
    flags_path = root / "review" / "flags.jsonl"
    if not flags_path.is_file():
        return []
    text = flags_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def build_server(root: Path | None = None) -> MCPServer:
    base = (root or DEFAULT_ROOT).resolve()
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, description="Review the agent's conclusion for one case: "
               "assessment, refund, responsibilities, conflicts, trace timeline and evidence refs.")
    async def review_case(case_id: str) -> dict[str, Any]:
        data = review_case_data(base, case_id)
        orphans = data["orphan_evidence_refs"]
        data["summary"] = (f"{data['assessment'].get('primary_issue')} · "
                           f"{len(data['timeline'])} trace events · {len(orphans)} orphan ref(s)")
        return data

    @apps.tool(resource_uri=UI_URI, visibility=["app"],
               description="Flag a case for manual review. Only callable from the app UI.")
    async def flag_case(case_id: str, reason_code: str) -> dict[str, Any]:
        return flag_case_data(base, case_id, reason_code)

    apps.add_html_resource(UI_URI, REVIEW_HTML, name="case-review",
                           title="Case review", description="Human review screen")

    server = MCPServer(
        "case-review",
        instructions="Read-only reviewer for day24 outputs and traces. "
                     "Case data is never modified.",
        extensions=[apps],
    )

    @server.tool(description="List the case_ids that have an output file.")
    async def list_cases() -> list[str]:
        outputs = base / "outputs"
        if not outputs.is_dir():
            return []
        return sorted(p.stem for p in outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    @server.tool(description="List cases flagged for manual review.")
    async def list_flagged() -> list[dict[str, Any]]:
        return list_flagged_data(base)

    return server


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()
