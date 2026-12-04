"""Counterexamples for the acceptance checklist and bounded sampling."""

from copy import deepcopy
import time

import pytest

from regression.metrics import compute_import_and_agent_metrics, render_markdown_report
from regression.runner import _match_question_replies
from regression.sample_draft import DraftSampler


def test_scores_actual_snapshot_and_ordered_join_columns():
    def ds(id_, table, snapshot=None):
        return {"id": id_, "schema_name": "demo", "table_name": table, "snapshot_date_column": snapshot}

    pairs = [["tenant_id", "tenant_id"], ["store_ref", "store_id"]]
    direct = {"left_dataset": "demo.receipts", "right_dataset": "demo.stores", "column_pairs": pairs}
    identity = {**direct, "right_dataset": "demo.receipts", "column_pairs": [["receipt_id", "receipt_id"]]}
    bridge = [identity, direct]
    checklist = {
        "snapshot_tables": [
            {"item": "demo.receipts", "accepted": ["ds", "as_of"], "evidence": "虚构夹具中的两个等价日期列。"},
            {"item": "demo.stores", "evidence": "夹具没有日期依据。"},
            "demo.products",
        ],
        "physical_join_links": [
            {"item": "Receipt.location->Store", "accepted": [[direct], bridge], "evidence": "虚构夹具的门店键。"},
            {"item": "category", "evidence": "虚构夹具没有外键声明。"},
        ],
    }
    draft = {
        "datasets": [ds("d1", "receipts", "created_at"), ds("d2", "stores"), ds("d3", "products", "ds")],
        "object_types": [{"id": "o1", "name": "Receipt"}, {"id": "o2", "name": "Store"}],
        "properties": [
            {"id": pid, "name": column}
            for pid, column in [("p1", "tenant_id"), ("p2", "store_ref"), ("p3", "tenant_id"), ("p4", "store_id")]
        ],
        "mappings": [
            {"id": f"m{i}", "type_id": f"o{i}", "sources": [{"id": "main", "dataset_id": f"d{i}", "key_columns": key}],
             "fields": {column: {"kind": "column", "source_id": "main", "column": column} for column in cols}}
            for i, key, cols in [
                (1, ["receipt_id"], ["tenant_id", "store_ref"]),
                (2, ["tenant_id", "store_id"], ["tenant_id", "store_id"]),
            ]
        ],
        "link_types": [{
            "id": "l1", "name": "location", "source_type_id": "o1", "target_type_id": "o2",
            "data_join": {"kind": "direct", "source_property_ids": ["p1", "p2"], "target_property_ids": ["p4", "p3"]},
        }],
    }
    original = deepcopy(draft)
    original["link_types"][0]["data_join"] = None
    original["datasets"][0]["snapshot_date_column"] = None

    def score(post):
        return compute_import_and_agent_metrics(
            mode="simplified", pre_draft=original, post_draft=post, expected_checklist=checklist,
        )

    result = score(draft)
    truth = result["checklist"]["truth"]
    assert truth["import"]["snapshot_columns"]["items"][0]["status"] == "incomplete"
    assert truth["final"]["snapshot_columns"]["items"] == [
        {"item": 1, "status": "incorrect", "reason": "wrong_snapshot_column"},
        {"item": 2, "status": "insufficient_evidence"},
        {"item": 3, "status": "insufficient_evidence"},
    ]
    assert truth["final"]["physical_joins"]["items"][0] == {
        "item": 1, "status": "incorrect", "reason": "wrong_join_column_order",
    }
    assert result["final_ontology"]["snapshot_columns"] == {"identified": 0, "total": 1}
    assert result["checklist"]["meets_baseline"] is False

    report = render_markdown_report({"cases": {"arch164": result}})
    assert "错误项：#1（连接列序或配对错误）" in report
    assert "证据不足项：#2、#3" in report
    for private_value in ("demo", "store_ref", "created_at", "Receipt"):
        assert private_value not in report
        assert private_value not in str(truth)

    draft["datasets"][0]["snapshot_date_column"] = "as_of"
    draft["link_types"][0]["data_join"]["target_property_ids"] = ["p3", "p4"]
    assert score(draft)["checklist"]["meets_baseline"] is True

    join = {
        "kind": "mapping_table", "dataset_id": "d1", "source_columns": ["receipt_id"],
        "target_columns": ["tenant_id", "store_ref"],
        "source_key": {"kind": "mapping_key"}, "target_key": {"kind": "mapping_key"},
    }
    draft["link_types"][0]["data_join"] = join
    assert score(draft)["checklist"]["meets_baseline"] is True
    join["target_columns"] = ["store_ref", "tenant_id"]
    assert score(draft)["checklist"]["truth"]["final"]["physical_joins"]["items"][0]["reason"] == "wrong_join_column_order"
    join["target_columns"] = ["tenant_id", "store_ref"]
    join["dataset_id"] = "d3"
    assert score(draft)["checklist"]["truth"]["final"]["physical_joins"]["items"][0]["reason"] == "wrong_join_dataset"


def test_names_only_checklist_cannot_pass():
    draft = {"datasets": [{"id": "one", "table_name": "receipts", "snapshot_date_column": "ds"}]}
    result = compute_import_and_agent_metrics(
        mode="simplified", pre_draft=draft, post_draft=draft,
        expected_checklist={"snapshot_tables": ["receipts"], "baseline": {"snapshot_hits": 1}},
    )
    assert result["final_ontology"]["snapshot_columns"] == {"identified": 0, "total": 0}
    assert result["checklist"]["meets_baseline"] is False


def test_question_reply_uses_header_scope_when_body_mentions_another_topic():
    question = {
        "header": "补全",
        "question": "暂缓观测对象绑定后，是否继续补全已经有依据的内容？",
        "options": [{"label": "先不执行（推荐）", "recommended": True}],
    }
    [reply] = _match_question_replies("arch164", [question])
    assert reply["chosen"] is None
    assert reply["source"] == "free_text_fallback"
    assert "直接补" in reply["other"]
    question["options"].append({"label": "补齐有依据的快照列和物理关联"})
    [reply] = _match_question_replies("arch164", [question])
    assert reply["chosen"] == "补齐有依据的快照列和物理关联"
    assert reply["source"] == "option_match"


def test_sampler_reports_nulls_fanout_and_bounds():
    class Cursor:
        queries = []

        def execute(self, sql):
            self.queries.append(sql)

        def fetchone(self):
            return (5, 4, 3, 7, 6, 4, 3, 6, 4)

    cursor = Cursor()
    sampler = DraftSampler(cursor, {"demo"}, 10, time.monotonic() + 5)
    result = sampler.join(("demo.receipts", "demo.stores", (("id", "receipt_id"),)))
    assert result["match_rate"] == 0.75
    assert result["foreign_key_null_rate"] == 0.2
    assert result["foreign_key_uniqueness"] == 0.75
    assert result["endpoint_key_uniqueness"] == 0.666667
    assert result["mean_fanout_when_matched"] == 2
    assert result["max_fanout_when_matched"] == 4
    assert cursor.queries[0].count("LIMIT 10") == 2
    assert "query_timeout = 3" in cursor.queries[0]

    with pytest.raises(ValueError, match="dataset_outside_allowed_schemas"):
        sampler.snapshot("other.receipts", "ds")
    sampler.deadline = time.monotonic() - 1
    with pytest.raises(TimeoutError):
        sampler.snapshot("demo.receipts", "ds")
    assert len(cursor.queries) == 1
