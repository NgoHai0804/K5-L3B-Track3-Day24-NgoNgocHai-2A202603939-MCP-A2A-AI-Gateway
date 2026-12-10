"""Bonus 2 · AG-UI: stream a case investigation to a web timeline + chat.

MCP connects the agent to data; AG-UI connects the agent to the human. This app wraps the
project's `solve_case`, `ResilientGateway` and `TraceWriter` with observing layers that push
AG-UI events onto an asyncio queue, then streams them as SSE.

Run:
    day24 mock-server                 # terminal 1
    python -m advanced.ag_ui.app      # terminal 2 -> http://127.0.0.1:8077
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from ag_ui.core import (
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
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

ROOT = Path(__file__).resolve().parents[2]
AGUI_TRACE = ROOT / "traces" / "agui-trace.jsonl"
REQUIRED_WORKFLOW_EVENTS = {"task_assigned", "tool_result_consumed", "handoff",
                            "policy_decided", "verification_completed"}
FRONTEND_HTML = Path(__file__).with_name("index.html").read_text(encoding="utf-8")


class ObservingGateway:
    """Same call()/try_call() interface as ResilientGateway, but emits AG-UI tool-call events."""

    def __init__(self, inner: ResilientGateway, queue: asyncio.Queue) -> None:
        self._inner = inner
        self._queue = queue

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tool_call_id = "tc_" + uuid.uuid4().hex[:12]
        self._queue.put_nowait(
            ToolCallStartEvent(tool_call_id=tool_call_id, tool_call_name=tool_name))
        self._queue.put_nowait(ToolCallArgsEvent(
            tool_call_id=tool_call_id, delta=json.dumps({"case_id": case_id, **arguments})))
        self._queue.put_nowait(ToolCallEndEvent(tool_call_id=tool_call_id))
        evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        summary = {
            "evidence_ref": evidence.get("evidence_ref"),
            "domain": evidence.get("domain"),
            "found": bool((evidence.get("data") or {}).get("found", True)),
        }
        self._queue.put_nowait(ToolCallResultEvent(
            message_id="msg_" + uuid.uuid4().hex[:12], tool_call_id=tool_call_id,
            content=json.dumps(summary)))
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")


class ObservingTrace:
    """Writes the real trace, then turns each observable event into STEP_* / STATE_DELTA."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue) -> None:
        self._inner = inner
        self._queue = queue

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        self._queue.put_nowait(StateDeltaEvent(delta=[{
            "op": "add", "path": "/timeline/-",
            "value": {
                "actor": event.get("actor"),
                "event_type": event.get("event_type"),
                "decision_code": event.get("decision_code"),
                "occurred_at": event.get("occurred_at"),
            },
        }]))
        event_type = kwargs.get("event_type")
        if event_type == "task_assigned" and kwargs.get("target"):
            self._queue.put_nowait(StepStartedEvent(step_name=kwargs["target"]))
        elif event_type in ("handoff", "policy_decided"):
            step = kwargs.get("actor") or kwargs.get("target")
            if step:
                self._queue.put_nowait(StepFinishedEvent(step_name=step))
        return event


def summarize_output(output: dict[str, Any]) -> str:
    assessment = output.get("assessment", {})
    refund = output.get("financial_resolution", {}).get("recommended_refund_brl", 0)
    return (f"Kết luận: {assessment.get('primary_issue')} ({assessment.get('case_status')}), "
            f"hoàn {refund} BRL, confidence {assessment.get('confidence')}.")


def answer_from_output(output: dict[str, Any], question: str) -> str:
    """Chat answers only from the stored output — no new evidence, no LLM."""
    q = question.lower()
    refund = output.get("financial_resolution", {})
    if any(word in q for word in ("refund", "hoàn", "bao nhiêu")):
        return f"Hoàn {refund.get('recommended_refund_brl')} {refund.get('currency', 'BRL')} " \
               f"({len(refund.get('refund_lines', []))} dòng)."
    if any(word in q for word in ("responsible", "trách nhiệm", "ai chịu")):
        parties = output.get("root_cause_analysis", {}).get("responsible_parties", [])
        return "Bên chịu trách nhiệm: " + ", ".join(
            f"{p.get('party_type')}:{p.get('party_id') or '-'}" for p in parties)
    if any(word in q for word in ("evidence", "bằng chứng", "ref")):
        return "Evidence refs: " + ", ".join(output.get("evidence_refs", []))
    if any(word in q for word in ("confidence", "tin cậy", "chắc")):
        return f"Confidence {output.get('assessment', {}).get('confidence')}."
    return summarize_output(output)


async def run_stream(case: dict[str, Any], gateway: Any, trace: Any, queue: asyncio.Queue,
                     thread_id: str, run_id: str,
                     solver: Callable[..., Any] = solve_case) -> AsyncIterator[str]:
    encoder = EventEncoder()
    state = {"case_id": case["case_id"], "status": "running", "timeline": [], "output": None}
    yield encoder.encode(RunStartedEvent(thread_id=thread_id, run_id=run_id))
    yield encoder.encode(StateSnapshotEvent(snapshot=dict(state)))

    task = asyncio.ensure_future(solver(case, gateway, trace))
    while True:
        getter = asyncio.ensure_future(queue.get())
        done, _ = await asyncio.wait({getter, task}, return_when=asyncio.FIRST_COMPLETED)
        if getter in done:
            yield encoder.encode(getter.result())
            continue
        getter.cancel()
        break
    while not queue.empty():
        yield encoder.encode(queue.get_nowait())

    try:
        output = task.result()
    except Exception as exc:  # noqa: BLE001 - any solver failure becomes RUN_ERROR
        yield encoder.encode(RunErrorEvent(message=str(exc) or type(exc).__name__,
                                           code=type(exc).__name__))
        return

    yield encoder.encode(StateDeltaEvent(delta=[{"op": "replace", "path": "/output",
                                                 "value": output}]))
    yield encoder.encode(StateDeltaEvent(delta=[{"op": "replace", "path": "/status",
                                                 "value": "done"}]))
    message_id = "msg_" + uuid.uuid4().hex[:12]
    yield encoder.encode(TextMessageStartEvent(message_id=message_id, role="assistant"))
    yield encoder.encode(TextMessageContentEvent(message_id=message_id,
                                                 delta=summarize_output(output)))
    yield encoder.encode(TextMessageEndEvent(message_id=message_id))
    yield encoder.encode(RunFinishedEvent(thread_id=thread_id, run_id=run_id, result=output))


def create_app() -> Starlette:
    outputs_by_thread: dict[str, dict[str, Any]] = {}
    contracts = Contracts(ROOT / "contracts" / "schemas")

    async def index(_request):
        return HTMLResponse(FRONTEND_HTML)

    async def run(request):
        body = await request.json()
        case_id = body.get("case_id") or "L3A_MOCK_001"
        thread_id = body.get("threadId") or "thread_" + uuid.uuid4().hex[:8]
        run_id = body.get("runId") or "run_" + uuid.uuid4().hex[:8]
        case = json.loads((ROOT / "inputs" / f"{case_id}.json").read_text(encoding="utf-8"))
        settings = Settings.load(ROOT)
        queue: asyncio.Queue = asyncio.Queue()

        async def events():
            async with connect_gateway(settings.mcp_endpoint, settings.team_api_key,
                                       contracts) as raw:
                gateway = ObservingGateway(ResilientGateway(raw), queue)
                trace = ObservingTrace(TraceWriter(AGUI_TRACE, contracts), queue)
                async for chunk in run_stream(case, gateway, trace, queue, thread_id, run_id):
                    if chunk.startswith("data:"):
                        payload = json.loads(chunk[len("data:"):].strip())
                        if payload.get("type") == "STATE_DELTA":
                            for patch in payload.get("delta", []):
                                if patch.get("path") == "/output" and patch.get("value"):
                                    outputs_by_thread[thread_id] = patch["value"]
                    yield chunk

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    async def chat(request):
        body = await request.json()
        output = outputs_by_thread.get(body.get("threadId", ""))
        if output is None:
            return JSONResponse({"reply": "Chưa có kết quả cho thread này."}, status_code=404)
        return JSONResponse({"reply": answer_from_output(output, body.get("message", ""))})

    return Starlette(routes=[Route("/", index), Route("/run", run, methods=["POST"]),
                             Route("/chat", chat, methods=["POST"])])


def main() -> None:
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=8077, log_level="warning")


if __name__ == "__main__":
    main()
