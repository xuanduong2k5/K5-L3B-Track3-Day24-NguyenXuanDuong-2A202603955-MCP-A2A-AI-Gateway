from __future__ import annotations

import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer

from student_agent.cases import CASE_ID_PATTERN

ROOT = Path(__file__).resolve().parents[2]
UI_URI = "ui://case-review/review.html"
REASON_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
_FLAG_LOCK = threading.Lock()


def _case_id(value: str) -> str:
    if not CASE_ID_PATTERN.fullmatch(value):
        raise ValueError("Invalid case_id")
    return value


def create_server(root: Path = ROOT) -> MCPServer:
    root = root.resolve()
    apps = Apps()
    apps.add_html_resource(
        UI_URI, (Path(__file__).parent / "review.html").read_text(encoding="utf-8")
    )

    def output_for(case_id: str) -> dict[str, Any]:
        path = root / "outputs" / f"{_case_id(case_id)}.json"
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict) or result.get("case_id") != case_id:
            raise ValueError("Output case_id does not match the requested case")
        return result

    def flags() -> list[dict[str, str]]:
        path = root / "review" / "flags.jsonl"
        if not path.exists():
            return []
        with path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def list_cases() -> dict[str, list[str]]:
        """List cases with a saved output available for review."""
        folder = root / "outputs"
        return {
            "case_ids": sorted(
                path.stem for path in folder.glob("*.json") if CASE_ID_PATTERN.fullmatch(path.stem)
            )
        }

    def list_flagged() -> dict[str, list[dict[str, str]]]:
        """List operator flags without modifying case outputs."""
        with _FLAG_LOCK:
            return {"flags": flags()}

    @apps.tool(resource_uri=UI_URI)
    def review_case(case_id: str) -> dict[str, Any]:
        """Review the decision, financial resolution, trace timeline and evidence linkage."""
        output = output_for(case_id)
        events = []
        owners: dict[str, set[str]] = {}
        trace_path = root / "traces" / "trace.jsonl"
        with trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                event = json.loads(line)
                if event.get("case_id") != case_id:
                    continue
                events.append(
                    {
                        "actor": event["actor"],
                        "event_type": event["event_type"],
                        "decision_code": event.get("decision_code"),
                        "occurred_at": event["occurred_at"],
                    }
                )
                if event["event_type"] == "tool_result_consumed":
                    for ref in event.get("evidence_refs", []):
                        owners.setdefault(ref, set()).add(event["actor"])
        return {
            "case_id": case_id,
            "assessment": output["assessment"],
            "financial_resolution": output["financial_resolution"],
            "responsible_parties": output["root_cause_analysis"]["responsible_parties"],
            "data_conflicts": output["data_conflicts"],
            "timeline": events,
            "evidence_refs": [
                {"ref": ref, "agents": sorted(owners.get(ref, set()))}
                for ref in output["evidence_refs"]
            ],
        }

    @apps.tool(resource_uri=UI_URI, visibility=["app"])
    def flag_case(case_id: str, reason_code: str) -> dict[str, Any]:
        """Flag a case once per reason code for human review."""
        output_for(case_id)
        if not REASON_PATTERN.fullmatch(reason_code):
            raise ValueError("Invalid reason_code")
        with _FLAG_LOCK:
            if any(
                flag["case_id"] == case_id and flag["reason_code"] == reason_code
                for flag in flags()
            ):
                return {"case_id": case_id, "reason_code": reason_code, "created": False}
            target = root / "review" / "flags.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "case_id": case_id,
                "reason_code": reason_code,
                "at": datetime.now(UTC).isoformat(),
            }
            with target.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return {"case_id": case_id, "reason_code": reason_code, "created": True}

    server = MCPServer("case-review", extensions=[apps])
    server.add_tool(list_cases)
    server.add_tool(list_flagged)
    return server


if __name__ == "__main__":
    create_server().run()
