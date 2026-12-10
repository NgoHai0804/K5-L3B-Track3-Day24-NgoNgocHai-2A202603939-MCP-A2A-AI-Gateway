"""Bonus 2 tests: AG-UI event ordering, state reconstruction, chat and error handling."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from advanced.ag_ui.app import (
    REQUIRED_WORKFLOW_EVENTS,
    ObservingGateway,
    ObservingTrace,
    answer_from_output,
    run_stream,
)
from student_agent.contracts import Contracts
from student_agent.trace import TraceWriter

CASE_ID = "L3A_MOCK_TEST"
EV_REF = "ev_cccccccccccccccccccc"
OUTPUT = {
    "schema_version": "day24-l3a-output-v2",
    "case_id": CASE_ID,
    "assessment": {"primary_issue": "canceled_order_paid", "case_status": "action_required",
                   "confidence": 0.9},
    "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                          "payment_references": [], "shipment_ids": []},
    "root_cause_analysis": {"ranked_causes": [{"cause_code": "CANCELED_ORDER_PAID", "rank": 1}],
                            "responsible_parties": [{"party_type": "platform", "party_id": None}]},
    "evidence_refs": [EV_REF],
    "data_conflicts": [],
    "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 42.0,
                             "refund_lines": [{"reason_code": "CANCELED_ORDER_PAID",
                                               "amount_brl": 42.0, "entity_id": "o1"}]},
    "resolution_actions": ["REFUND_CUSTOMER"],
}


class FakeInner:
    async def list_tools(self) -> list[str]:
        return ["get_order"]

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict:
        return {"schema_version": "day26-mcp-evidence-v1", "evidence_ref": EV_REF,
                "result_hash": "sha256:" + "0" * 64, "domain": "order",
                "data": {"order_id": "o1", "found": True}}


async def fake_solver(case, gateway, trace):
    case_id = case["case_id"]
    trace.emit(case_id=case_id, event_type="task_assigned", actor="coordinator",
               target="order-agent", decision_code="LOOKUP_ORDER")
    evidence = await gateway.call("get_order", case_id=case_id, order_id="o1")
    trace.emit(case_id=case_id, event_type="tool_result_consumed", actor="order-agent",
               tool_name="get_order", evidence_refs=[evidence["evidence_ref"]])
    trace.emit(case_id=case_id, event_type="handoff", actor="order-agent",
               target="coordinator", decision_code="ORDER_FOUND")
    trace.emit(case_id=case_id, event_type="task_assigned", actor="coordinator",
               target="policy-agent", decision_code="POLICY_REFUND")
    trace.emit(case_id=case_id, event_type="policy_decided", actor="policy-agent",
               decision_code="POLICY_OK", evidence_refs=[evidence["evidence_ref"]])
    trace.emit(case_id=case_id, event_type="verification_completed", actor="verifier",
               decision_code="PASS", evidence_refs=[evidence["evidence_ref"]])
    return dict(OUTPUT)


async def failing_solver(case, gateway, trace):
    raise RuntimeError("solver boom")


def _apply_patch(state: dict, patch: dict) -> None:
    parts = patch["path"].split("/")[1:]
    key = parts.pop()
    node = state
    for part in parts:
        node = node.setdefault(part, {})
    if key == "-":
        node.append(patch["value"])
    else:
        node[key] = patch["value"]


def _decode(chunks: list[str]) -> list[dict]:
    events = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[len("data:"):].strip()))
    return events


def _collect(tmp_path: Path, solver) -> list[dict]:
    contracts = Contracts(Path("contracts") / "schemas")
    case = {"case_id": CASE_ID, "referenced_order_ids": ["o1"]}

    async def run():
        queue: asyncio.Queue = asyncio.Queue()
        gateway = ObservingGateway(FakeInner(), queue)  # type: ignore[arg-type]
        trace = ObservingTrace(TraceWriter(tmp_path / f"{CASE_ID}_trace.jsonl", contracts), queue)
        chunks = [chunk async for chunk in run_stream(case, gateway, trace, queue, "t1", "r1",
                                                      solver=solver)]
        return chunks

    return _decode(asyncio.run(run()))


def test_event_ordering_rules(tmp_path):
    events = _collect(tmp_path, fake_solver)
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"

    message_ids = [e["messageId"] for e in events if e["type"] == "TEXT_MESSAGE_START"]
    assert all(e["messageId"] in message_ids
               for e in events if e["type"] in ("TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"))

    starts = [e["toolCallId"] for e in events if e["type"] == "TOOL_CALL_START"]
    for tool_call_id in starts:
        kinds = {e["type"] for e in events if e.get("toolCallId") == tool_call_id}
        assert {"TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"} <= kinds

    started = [e["stepName"] for e in events if e["type"] == "STEP_STARTED"]
    finished = [e["stepName"] for e in events if e["type"] == "STEP_FINISHED"]
    assert sorted(started) == sorted(finished) and started


def test_state_reconstruction_has_required_events(tmp_path):
    events = _collect(tmp_path, fake_solver)
    snapshot = next(e for e in events if e["type"] == "STATE_SNAPSHOT")["snapshot"]
    state = json.loads(json.dumps(snapshot))
    for event in events:
        if event["type"] == "STATE_DELTA":
            for patch in event["delta"]:
                _apply_patch(state, patch)

    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    timeline_types = {item["event_type"] for item in state["timeline"]}
    assert timeline_types >= REQUIRED_WORKFLOW_EVENTS


def test_chat_answers_only_from_output():
    assert "42.0" in answer_from_output(OUTPUT, "hoàn bao nhiêu?")
    assert "platform" in answer_from_output(OUTPUT, "ai chịu trách nhiệm?")
    assert EV_REF in answer_from_output(OUTPUT, "evidence nào?")
    assert "0.9" in answer_from_output(OUTPUT, "confidence?")


def test_solver_error_becomes_run_error(tmp_path):
    events = _collect(tmp_path, failing_solver)
    assert events[0]["type"] == "RUN_STARTED"
    assert events[-1]["type"] == "RUN_ERROR"
    assert "solver boom" in events[-1]["message"]
