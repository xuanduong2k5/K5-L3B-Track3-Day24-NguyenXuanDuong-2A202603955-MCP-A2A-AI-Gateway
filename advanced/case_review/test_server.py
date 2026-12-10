import asyncio
import json

from mcp import Client

from advanced.case_review.server import UI_URI, create_server


def test_mcp_app_tools_and_evidence_linkage(tmp_path):
    output_dir = tmp_path / "outputs"
    trace_dir = tmp_path / "traces"
    output_dir.mkdir()
    trace_dir.mkdir()
    linked, unlinked = "ev_MOCK_" + "a" * 24, "ev_MOCK_" + "b" * 24
    (output_dir / "CASE_001.json").write_text(
        json.dumps(
            {
                "case_id": "CASE_001",
                "assessment": {"primary_issue": "insufficient_evidence"},
                "financial_resolution": {"recommended_refund_brl": 0, "refund_lines": []},
                "root_cause_analysis": {"responsible_parties": []},
                "data_conflicts": [],
                "evidence_refs": [linked, unlinked],
            }
        ),
        encoding="utf-8",
    )
    (trace_dir / "trace.jsonl").write_text(
        json.dumps(
            {
                "case_id": "CASE_001",
                "event_type": "tool_result_consumed",
                "actor": "order-agent",
                "occurred_at": "2026-01-01T00:00:00Z",
                "evidence_refs": [linked],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    server = create_server(tmp_path)

    async def scenario():
        async with Client(server) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
            assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
            resource = await client.read_resource(UI_URI)
            assert resource.contents[0].mime_type == "text/html;profile=mcp-app"
            result = await client.call_tool("review_case", {"case_id": "CASE_001"})
            assert result.structured_content["evidence_refs"] == [
                {"ref": linked, "agents": ["order-agent"]},
                {"ref": unlinked, "agents": []},
            ]
            assert result.content
            invalid = await client.call_tool("review_case", {"case_id": "../secrets"})
            assert invalid.is_error
            invalid_reason = await client.call_tool(
                "flag_case", {"case_id": "CASE_001", "reason_code": "../BAD"}
            )
            assert invalid_reason.is_error
            args = {"case_id": "CASE_001", "reason_code": "MANUAL_REVIEW"}
            assert (await client.call_tool("flag_case", args)).structured_content["created"]
            assert not (await client.call_tool("flag_case", args)).structured_content["created"]
            assert (
                len((await client.call_tool("list_flagged", {})).structured_content["flags"]) == 1
            )
            assert (await client.call_tool("list_cases", {})).structured_content["case_ids"] == [
                "CASE_001"
            ]

    asyncio.run(scenario())
    assert len((tmp_path / "review" / "flags.jsonl").read_text().splitlines()) == 1
