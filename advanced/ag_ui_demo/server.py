from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from ag_ui.core.events import (
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import ResilientGateway
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

ROOT = Path(__file__).resolve().parents[2]
LOG = logging.getLogger(__name__)


def _id() -> str:
    return uuid.uuid4().hex


class ObservingGateway:
    def __init__(self, gateway: ResilientGateway, emit: Callable[[Any], None]) -> None:
        self.gateway = gateway
        self.emit = emit

    async def list_tools(self) -> list[str]:
        return await self.gateway.list_tools()

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> Any:
        call_id = _id()
        self.emit(ToolCallStartEvent(toolCallId=call_id, toolCallName=tool_name))
        safe_args = {"case_id": case_id}
        if "topic" in arguments:
            safe_args["topic"] = arguments["topic"]
        self.emit(ToolCallArgsEvent(toolCallId=call_id, delta=json.dumps(safe_args)))
        before = self.gateway.stats.retries
        try:
            outcome = await self.gateway.try_call(tool_name, case_id=case_id, **arguments)
        except Exception:
            self.emit(ToolCallEndEvent(toolCallId=call_id))
            self.emit(
                ToolCallResultEvent(
                    messageId=_id(),
                    toolCallId=call_id,
                    content=json.dumps({"status": "error"}),
                    role="tool",
                )
            )
            raise
        retries = self.gateway.stats.retries - before
        if retries:
            self.emit(
                StateDeltaEvent(
                    delta=[
                        {
                            "op": "add",
                            "path": "/timeline/-",
                            "value": {
                                "event_type": "retry",
                                "actor": "gateway",
                                "count": retries,
                                "tool_name": tool_name,
                            },
                        }
                    ]
                )
            )
        self.emit(ToolCallEndEvent(toolCallId=call_id))
        summary: dict[str, Any] = {"status": "ok" if outcome.ok else "unavailable"}
        if outcome.evidence is not None:
            summary.update(
                {
                    "evidence_ref": outcome.evidence["evidence_ref"],
                    "domain": outcome.evidence["domain"],
                    "found": outcome.evidence.get("data", {}).get("found", True),
                }
            )
        if outcome.error_kind is not None:
            summary["error_kind"] = str(outcome.error_kind)
        self.emit(
            ToolCallResultEvent(
                messageId=_id(), toolCallId=call_id, content=json.dumps(summary), role="tool"
            )
        )
        return outcome


class ObservingTrace:
    def __init__(self, trace: TraceWriter, emit: Callable[[Any], None]) -> None:
        self.trace = trace
        self.send = emit
        self.open_steps: dict[str, str] = {}

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self.trace.emit(**kwargs)
        kind = event["event_type"]
        if kind == "task_assigned":
            target = event["target"]
            step = f"{target}:{event['decision_code']}:{_id()[:8]}"
            self.open_steps[target] = step
            self.send(StepStartedEvent(stepName=step))
        elif kind == "handoff":
            step = self.open_steps.pop(event["actor"], None)
            if step:
                self.send(StepFinishedEvent(stepName=step))
        visible = {
            key: event[key]
            for key in (
                "event_type",
                "actor",
                "target",
                "decision_code",
                "tool_name",
                "occurred_at",
            )
            if key in event
        }
        self.send(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": visible}]))
        return event

    def close_steps(self) -> None:
        for step in self.open_steps.values():
            self.send(StepFinishedEvent(stepName=step))
        self.open_steps.clear()


def answer_question(output: dict[str, Any], question: str) -> str:
    text = question.lower()
    if any(word in text for word in ("hoàn", "refund", "bao nhiêu", "tiền")):
        amount = output["financial_resolution"]["recommended_refund_brl"]
        return f"Số tiền hoàn đề xuất: {amount:.2f} BRL."
    if any(word in text for word in ("chịu trách nhiệm", "trách nhiệm", "responsible")):
        parties = output["root_cause_analysis"]["responsible_parties"]
        return "Bên chịu trách nhiệm: " + ", ".join(p["party_type"] for p in parties)
    if any(word in text for word in ("evidence", "bằng chứng", "chứng cứ")):
        return "Evidence: " + ", ".join(output["evidence_refs"])
    return (
        f"Kết luận: {output['assessment']['primary_issue']}; "
        f"trạng thái: {output['assessment']['case_status']}."
    )


@asynccontextmanager
async def gateway_from_env() -> AsyncIterator[ResilientGateway]:
    settings = Settings.load(ROOT)
    async with connect_gateway(
        settings.mcp_endpoint, settings.team_api_key, Contracts(ROOT / "contracts" / "schemas")
    ) as raw:
        yield ResilientGateway(raw)


def case_from_disk(case_id: str) -> dict[str, Any]:
    if not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError("Invalid case_id")
    cases = load_case_set(ROOT).cases
    if case_id not in cases:
        raise ValueError("Case not found")
    return cases[case_id]


async def stream_events(
    request: RunAgentInput,
    sessions: dict[str, dict[str, Any]],
    *,
    get_case: Callable[[str], dict[str, Any]] = case_from_disk,
    gateway_factory: Any = gateway_from_env,
    solver: Any = solve_case,
    trace_path: Path = ROOT / "traces" / "agui-trace.jsonl",
) -> AsyncIterator[str]:
    encoder = EventEncoder()
    queue: asyncio.Queue[Any] = asyncio.Queue()
    done = object()

    async def work() -> None:
        observing_trace: ObservingTrace | None = None
        queue.put_nowait(RunStartedEvent(threadId=request.thread_id, runId=request.run_id))
        try:
            props = request.forwarded_props or {}
            question = props.get("question")
            if not question and not props.get("case_id"):
                question = next(
                    (
                        message.content
                        for message in reversed(request.messages)
                        if message.role == "user" and isinstance(message.content, str)
                    ),
                    None,
                )
            if question:
                if not isinstance(question, str) or request.thread_id not in sessions:
                    raise ValueError("No previous investigation for this thread")
                output = sessions[request.thread_id]
                answer = answer_question(output, question)
            else:
                case_id = props.get("case_id", "")
                if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
                    raise ValueError("Invalid case_id")
                case = get_case(case_id)
                queue.put_nowait(
                    StateSnapshotEvent(
                        snapshot={
                            "status": "running",
                            "timeline": [],
                            "output": None,
                        }
                    )
                )
                observing_trace = ObservingTrace(
                    TraceWriter(trace_path, Contracts(ROOT / "contracts" / "schemas")),
                    queue.put_nowait,
                )
                observing_trace.emit(
                    case_id=case_id, event_type="case_received", actor="coordinator"
                )
                async with gateway_factory() as gateway:
                    output = await solver(
                        case, ObservingGateway(gateway, queue.put_nowait), observing_trace
                    )
                Contracts(ROOT / "contracts" / "schemas").validate_output(output, "AG-UI output")
                if output.get("case_id") != case_id:
                    raise ValueError("Solver returned an output for a different case")
                observing_trace.emit(
                    case_id=case_id, event_type="case_finalized", actor="coordinator"
                )
                observing_trace.close_steps()
                sessions[request.thread_id] = output
                queue.put_nowait(
                    StateDeltaEvent(
                        delta=[
                            {"op": "replace", "path": "/output", "value": output},
                            {"op": "replace", "path": "/status", "value": "done"},
                        ]
                    )
                )
                answer = answer_question(output, "")
            message_id = _id()
            queue.put_nowait(TextMessageStartEvent(messageId=message_id, role="assistant"))
            queue.put_nowait(TextMessageContentEvent(messageId=message_id, delta=answer))
            queue.put_nowait(TextMessageEndEvent(messageId=message_id))
            queue.put_nowait(RunFinishedEvent(threadId=request.thread_id, runId=request.run_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.exception("AG-UI investigation failed")
            if observing_trace:
                observing_trace.close_steps()
            queue.put_nowait(
                RunErrorEvent(
                    message=f"Không thể hoàn tất điều tra ({type(exc).__name__}).",
                    code="INVESTIGATION_FAILED",
                )
            )
        finally:
            queue.put_nowait(done)

    task = asyncio.create_task(work())
    try:
        while True:
            event = await queue.get()
            if event is done:
                break
            yield encoder.encode(event)
    finally:
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def create_app() -> Starlette:
    sessions: dict[str, dict[str, Any]] = {}

    async def index(request: Request) -> FileResponse:
        return FileResponse(Path(__file__).parent / "index.html")

    async def run(request: Request) -> StreamingResponse | JSONResponse:
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"error": "Origin not allowed"}, status_code=403)
        try:
            body = RunAgentInput.model_validate(await request.json())
        except ValueError:
            return JSONResponse({"error": "Invalid RunAgentInput"}, status_code=400)
        return StreamingResponse(
            stream_events(body, sessions),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return Starlette(routes=[Route("/", index), Route("/run", run, methods=["POST"])])


app = create_app()
