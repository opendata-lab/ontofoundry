"""Unit tests for full-flow E2E fixture definitions and strict transcript verification helpers."""

from __future__ import annotations

import json

from scripts.e2e.dataagent_setup import (
    verify_exact_qa_amount,
    verify_qa_transcript,
    verify_read_material_called,
)
from scripts.e2e.fixtures import (
    MATERIAL_ONLY_METRIC_NAME,
    MATERIAL_ONLY_METRIC_TITLE,
    QA_EXPECTED_ORDER_TOTAL,
    QA_STORE_ID,
    build_business_spec_markdown,
    build_retail_seed_dml,
    find_material_only_line_range,
)


def _msg_with_tool(tool_name: str, payload: object, *, is_error: bool = False, tool_input: dict | None = None) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {
        "role": "assistant",
        "blocks": [
            {
                "type": "tool_use",
                "tool_name": tool_name,
                "input": tool_input or {},
                "is_error": is_error,
                "output": [{"text": text}],
            }
        ],
    }


def test_fixtures_include_cancelled_order_for_qa_store_and_material_only_metric() -> None:
    dml = build_retail_seed_dml("of_ff_retail_unit")
    assert "('ORD-20260106', 'ST-002', '2026-01-28', 'cancelled', 150.00)" in dml
    assert "('OI-009', 'ORD-20260106', 'PD-101', 6, 150.00)" in dml

    spec = build_business_spec_markdown("of_ff_retail_unit")
    assert MATERIAL_ONLY_METRIC_NAME in spec
    assert MATERIAL_ONLY_METRIC_TITLE in spec
    line_start, line_end = find_material_only_line_range(spec)
    assert 1 <= line_start <= line_end
    lines = spec.splitlines()
    block = "\n".join(lines[line_start - 1 : line_end])
    assert MATERIAL_ONLY_METRIC_NAME in block and "100" in block


def test_verify_exact_qa_amount_parses_numbers_not_substrings() -> None:
    assert verify_exact_qa_amount("**星帆西湖店有效订单总额 = 306.00 元**", 306)["matched"] is True
    assert verify_exact_qa_amount("有效订单总额为 306 元，已排除取消订单 150.00 元。", 306)["matched"] is True
    assert verify_exact_qa_amount("星帆西湖店有效订单总额为 306.0 元", 306)["matched"] is True
    assert verify_exact_qa_amount("我先加载语义说明。## 有效订单总额：306.00 元", 306)["matched"] is True
    assert verify_exact_qa_amount("我先确认门店。**有效订单总额：306.00 元**", 306)["matched"] is True
    assert verify_exact_qa_amount("有效订单总额为 **￥306.00 元**。取消订单为 **150.00 元**。", 306)["matched"] is True
    assert verify_exact_qa_amount("有效订单总额是 **456.00 元**（对账基准 **306 元**）", 306)["matched"] is False

    # Must NOT match substrings like 1306, 1,306, 3060, 306.50, or unfiltered sum 456.00
    assert verify_exact_qa_amount("星帆西湖店有效订单总额 = 1306.00 元", 306)["matched"] is False
    assert verify_exact_qa_amount("星帆西湖店有效订单总额 = 1,306.00 元", 306)["matched"] is False
    assert verify_exact_qa_amount("星帆西湖店有效订单总额 = 3060 元", 306)["matched"] is False
    assert verify_exact_qa_amount("星帆西湖店有效订单总额 = 306.50 元", 306)["matched"] is False
    assert verify_exact_qa_amount("星帆西湖店有效订单总额 = 456.00 元", 306)["matched"] is False
    assert verify_exact_qa_amount("有效订单总额：-306.00 元", 306)["matched"] is False
    assert verify_exact_qa_amount("有效订单总额：306 元 5 角", 306)["matched"] is False
    assert verify_exact_qa_amount("有效订单总额：456 元（对账基准 306 元）", 306)["matched"] is False
    assert verify_exact_qa_amount("我先确认门店。**有效订单总额：456 元**（对账基准 306 元）", 306)["matched"] is False
    assert verify_exact_qa_amount("有效订单总额：456 元\n有效订单总额：306 元", 306)["matched"] is False


def test_verify_read_material_called() -> None:
    ok_msgs = {
        "items": [
            _msg_with_tool(
                "read_material",
                {
                    "mode": "lines",
                    "material": {"id": "mat-123"},
                    "content": "高价值订单定义",
                    "line_start": 26,
                    "line_end": 27,
                },
                tool_input={"material_id": "mat-123"},
            )
        ]
    }
    assert verify_read_material_called(ok_msgs, expected_material_id="mat-123")["ok"] is True
    assert verify_read_material_called(ok_msgs, expected_material_id="mat-other")["ok"] is False

    err_msgs = {
        "items": [
            _msg_with_tool(
                "read_material",
                {"code": "not_found"},
                is_error=True,
                tool_input={"material_id": "mat-123"},
            )
        ]
    }
    assert verify_read_material_called(err_msgs, expected_material_id="mat-123")["ok"] is False

    outline_msgs = {
        "items": [
            _msg_with_tool(
                "read_material",
                {
                    "mode": "outline",
                    "material": {"id": "mat-123"},
                    "items": [{"title": "业务指标"}],
                },
            ),
        ]
    }
    assert verify_read_material_called(outline_msgs, expected_material_id="mat-123")["ok"] is False


def test_verify_qa_transcript_requires_all_core_checks() -> None:
    vid = "11111111-1111-4111-8111-111111111111"
    good_messages = {
        "items": [
            _msg_with_tool(
                "search_ontology",
                {"workspace_id": "ws-1", "version_id": vid, "version_number": 3, "items": []},
            ),
            _msg_with_tool(
                "resolve_entity",
                {
                    "workspace_id": "ws-1",
                    "version_id": vid,
                    "version_number": 3,
                    "status": "MATCHED",
                    "candidates": [{"identifiers": {"store_id": QA_STORE_ID}}],
                },
            ),
            _msg_with_tool(
                "odw_query_readonly",
                {"kind": "query_result", "rows": [{"total": 306.0}], "row_count": 1},
            ),
        ]
    }
    base_res = {
        "status": "finished",
        "answer_text": "**星帆西湖店有效订单总额 = 306.00 元**（排除已取消订单 150.00 元）",
        "messages": good_messages,
    }
    def verify(result=base_res, *, version_id=vid, version_number=3, query_count=1, entity=QA_STORE_ID):
        return verify_qa_transcript(
            qa_res=result,
            expected_amount=QA_EXPECTED_ORDER_TOTAL,
            expected_version_id=version_id,
            expected_version_number=version_number,
            expected_entity_identifier=entity,
            doris_query_log_count=query_count,
        )

    assert verify()["passed"] is True

    bad_status = verify({**base_res, "status": "failed"})
    assert bad_status["passed"] is False and bad_status["task_succeeded"] is False

    for bad_ver in (verify(version_number=2), verify(version_id="older-version")):
        assert bad_ver["passed"] is False and bad_ver["version_matched"] is False

    # Failed resolve_entity must fail even if SQL fallback got 306
    fallback_messages = {
        "items": [
            good_messages["items"][0],
            _msg_with_tool("resolve_entity", "错误 [MCP_TOOL_ERROR]", is_error=True),
            good_messages["items"][2],
        ]
    }
    for bad_resolve in (verify({**base_res, "messages": fallback_messages}), verify(entity="ST-00")):
        assert bad_resolve["passed"] is False and bad_resolve["resolve_entity_succeeded"] is False

    no_doris = verify(query_count=0)
    assert no_doris["passed"] is False and no_doris["doris_query_succeeded"] is False
