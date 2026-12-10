"""Bonus 1 tests: in-process MCP Apps client for the `case-review` server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import Client

from advanced.mcp_apps.case_review import UI_URI, build_server

CASE = "L3A_MOCK_TEST"
REF_CONSUMED = "ev_aaaaaaaaaaaaaaaaaaaa"
REF_ORPHAN = "ev_bbbbbbbbbbbbbbbbbbbb"
MIME = "text/html;profile=mcp-app"


def _make_root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": CASE,
        "assessment": {"primary_issue": "canceled_order_paid", "case_status": "action_required",
                       "confidence": 0.9},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "CANCELED_ORDER_PAID", "rank": 1}],
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
        },
        "evidence_refs": [REF_CONSUMED, REF_ORPHAN],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 10.0,
                                 "refund_lines": [{"reason_code": "CANCELED_ORDER_PAID",
                                                   "amount_brl": 10.0, "entity_id": "o1"}]},
        "resolution_actions": ["REFUND_CUSTOMER"],
    }
    (tmp_path / "outputs" / f"{CASE}.json").write_text(json.dumps(output), encoding="utf-8")
    event = {
        "schema_version": "day24-trace-event-v1", "event_id": "evt_aaaaaaaaaaaaaaaa",
        "case_id": CASE, "event_type": "tool_result_consumed",
        "occurred_at": "2018-01-01T00:00:00Z",
        "actor": "order-agent", "tool_name": "get_order", "evidence_refs": [REF_CONSUMED],
    }
    (tmp_path / "traces" / "trace.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    return tmp_path


def _run(coro):
    return asyncio.run(coro)


def test_tools_expose_ui_metadata(tmp_path):
    root = _make_root(tmp_path)

    async def check():
        async with Client(build_server(root)) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        assert "review_case" in tools and "flag_case" in tools
        assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
        assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]

    _run(check())


def test_read_resource_serves_app_mime(tmp_path):
    root = _make_root(tmp_path)

    async def check():
        async with Client(build_server(root)) as client:
            resource = await client.read_resource(UI_URI)
        assert resource.contents[0].mime_type == MIME
        assert resource.contents[0].text.lstrip().lower().startswith("<!doctype html")

    _run(check())


def test_review_case_detects_orphan_reference(tmp_path):
    root = _make_root(tmp_path)

    async def check():
        async with Client(build_server(root)) as client:
            result = await client.call_tool("review_case", {"case_id": CASE})
        assert result.is_error is False
        assert result.structured_content["orphan_evidence_refs"] == [REF_ORPHAN]
        linked = {r["evidence_ref"]: r["consumed_by"]
                  for r in result.structured_content["evidence_refs"]}
        assert linked[REF_CONSUMED] == "order-agent"
        assert linked[REF_ORPHAN] is None

    _run(check())


def test_case_id_traversal_is_rejected(tmp_path):
    root = _make_root(tmp_path)

    async def check():
        async with Client(build_server(root)) as client:
            result = await client.call_tool("review_case", {"case_id": "../secrets"})
        assert result.is_error is True

    _run(check())


def test_flag_case_is_idempotent(tmp_path):
    root = _make_root(tmp_path)

    flag_args = {"case_id": CASE, "reason_code": "NEEDS_REVIEW"}

    async def check():
        async with Client(build_server(root)) as client:
            first = await client.call_tool("flag_case", flag_args)
            second = await client.call_tool("flag_case", flag_args)
            flagged = await client.call_tool("list_flagged", {})
        assert first.structured_content["duplicate"] is False
        assert second.structured_content["duplicate"] is True
        lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        assert flagged.is_error is False

    _run(check())
