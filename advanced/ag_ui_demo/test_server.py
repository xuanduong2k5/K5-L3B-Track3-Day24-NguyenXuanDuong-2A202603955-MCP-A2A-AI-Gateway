import asyncio
import json
from contextlib import asynccontextmanager

from ag_ui.core.types import RunAgentInput

from advanced.ag_ui_demo.server import stream_events
from student_agent.resilience import ResilientGateway, RetryPolicy


class MockSource:
    def __init__(self):
        self.calls = 0

    async def list_tools(self):
        return [
            "get_order",
            "get_order_items",
            "get_payments",
            "get_shipment",
            "get_refunds",
            "get_policy",
        ]

    async def call(self, tool_name, *, case_id, **arguments):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("503 service unavailable")
        domains = {
            "get_order": "order",
            "get_order_items": "item",
            "get_payments": "payment",
            "get_shipment": "shipment",
            "get_refunds": "refund",
            "get_policy": "policy",
        }
        return {
            "evidence_ref": f"ev_MOCK_{self.calls:024d}",
            "domain": domains[tool_name],
            "data": {"order_id": arguments.get("order_id"), "found": False},
        }


@asynccontextmanager
async def mock_gateway():
    async def no_wait(_):
        return None

    yield ResilientGateway(MockSource(), RetryPolicy(max_attempts=2, base_delay=0), sleep=no_wait)


def request(props, run_id="run1"):
    return RunAgentInput.model_validate(
        {
            "threadId": "thread1",
            "runId": run_id,
            "messages": [],
            "state": {},
            "tools": [],
            "context": [],
            "forwardedProps": props,
        }
    )


async def collect(request_data, sessions, tmp_path, **kwargs):
    case = {"case_id": "CASE_001", "referenced_order_ids": ["private-order-id"]}
    events = []
    async for chunk in stream_events(
        request_data,
        sessions,
        get_case=lambda _: case,
        gateway_factory=mock_gateway,
        trace_path=tmp_path / "agui-trace.jsonl",
        **kwargs,
    ):
        events.append(json.loads(chunk.removeprefix("data: ").strip()))
    return events


def test_stream_order_state_retry_and_follow_up(tmp_path):
    async def scenario():
        sessions = {}
        events = await collect(request({"case_id": "CASE_001"}), sessions, tmp_path)
        assert events[0]["type"] == "RUN_STARTED"
        assert events[-1]["type"] == "RUN_FINISHED"
        assert not any(event["type"] == "RUN_ERROR" for event in events)
        tool_events = {}
        started_steps = set()
        finished_steps = set()
        state = {}
        message_events = []
        for event in events:
            kind = event["type"]
            if kind.startswith("TOOL_CALL_"):
                tool_events.setdefault(event["toolCallId"], []).append(kind)
            if kind.startswith("TEXT_MESSAGE_"):
                message_events.append((kind, event["messageId"]))
            if kind == "STEP_STARTED":
                started_steps.add(event["stepName"])
            if kind == "STEP_FINISHED":
                finished_steps.add(event["stepName"])
            if kind == "STATE_SNAPSHOT":
                state = event["snapshot"]
            if kind == "STATE_DELTA":
                for patch in event["delta"]:
                    if patch["path"] == "/timeline/-":
                        state["timeline"].append(patch["value"])
                    elif patch["path"] in {"/output", "/status"}:
                        state[patch["path"][1:]] = patch["value"]
        assert started_steps and started_steps == finished_steps
        assert all(
            sequence
            == [
                "TOOL_CALL_START",
                "TOOL_CALL_ARGS",
                "TOOL_CALL_END",
                "TOOL_CALL_RESULT",
            ]
            for sequence in tool_events.values()
        )
        assert [event[0] for event in message_events] == [
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
        ]
        assert len({event[1] for event in message_events}) == 1
        assert state["status"] == "done" and state["output"]["case_id"] == "CASE_001"
        kinds = {event["event_type"] for event in state["timeline"]}
        assert {
            "case_received",
            "task_assigned",
            "tool_result_consumed",
            "handoff",
            "verification_completed",
            "case_finalized",
            "retry",
        } <= kinds
        assert "private-order-id" not in json.dumps(
            [event for event in events if event["type"] in {"TOOL_CALL_ARGS", "TOOL_CALL_RESULT"}]
        )
        follow_up = await collect(
            request({"question": "Hoàn bao nhiêu?"}, "run2"), sessions, tmp_path
        )
        assert follow_up[0]["type"] == "RUN_STARTED"
        assert follow_up[-1]["type"] == "RUN_FINISHED"
        assert any(
            "0.00 BRL" in event.get("delta", "")
            for event in follow_up
            if event["type"] == "TEXT_MESSAGE_CONTENT"
        )
        message_request = RunAgentInput.model_validate(
            {
                "threadId": "thread1",
                "runId": "run3",
                "messages": [{"id": "msg1", "role": "user", "content": "Hoàn bao nhiêu?"}],
                "forwardedProps": {},
            }
        )
        message_events = await collect(message_request, sessions, tmp_path)
        assert any(
            "0.00 BRL" in event.get("delta", "")
            for event in message_events
            if event["type"] == "TEXT_MESSAGE_CONTENT"
        )

    asyncio.run(scenario())


def test_solver_failure_ends_with_run_error(tmp_path):
    async def broken_solver(case, gateway, trace):
        raise NotImplementedError("solver unavailable")

    async def scenario():
        events = await collect(request({"case_id": "CASE_001"}), {}, tmp_path, solver=broken_solver)
        assert events[0]["type"] == "RUN_STARTED"
        assert events[-1]["type"] == "RUN_ERROR"
        assert "NotImplementedError" in events[-1]["message"]
        assert not any(event["type"] == "RUN_FINISHED" for event in events)

    asyncio.run(scenario())
