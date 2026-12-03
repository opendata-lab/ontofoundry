"""Behaviour added while preparing the end-to-end demo: a modeling transcript
the browser can render, and validation that names what a model is missing."""

from uuid import uuid4

from test_modeling import ROOT

from ontofoundry_api.api.agent_conversation import present_messages
from ontofoundry_api.domain.instance_validation import add_definition_warnings
from ontofoundry_api.domain.models import OntologyDraft


def run_message():
    huge = "x" * 30000
    return {
        "sender_type": "assistant",
        "content": "最终回答" * 1000,
        "blocks": [{"type": "tool_use", "output": [{"type": "text", "text": huge}]}],
        "records": [
            {
                "event_type": "tool.completed",
                "data": {
                    "output": [{"type": "text", "text": huge}],
                    "input": {"command": huge, "file_path": "a.json"},
                },
            },
            {
                "event_type": "content.completed",
                "data": {"kind": "reasoning", "text": huge},
            },
            {"event_type": "content.completed", "data": {"kind": "answer", "text": huge}},
        ],
    }


def test_transcript_is_passed_through_without_truncation():
    original = run_message()
    assert present_messages([original]) == [original]





def test_object_without_properties_is_a_warning(client):
    draft = client.post(ROOT + "/sessions", json={}).json()["draft"]
    kind = draft["object_types"][0]
    bare = {
        **kind,
        "id": str(uuid4()),
        "display_name": "退货单",
        "name": "return_order",
        "title_property_id": None,
    }
    draft["object_types"].append(bare)
    report = add_definition_warnings(
        {"errors": [], "warnings": [], "publishable": True},
        OntologyDraft.model_validate(draft),
    )
    codes = {w["code"]: w["message"] for w in report["warnings"]}
    assert "退货单" in codes["OBJECT_WITHOUT_PROPERTIES"]
    # Neither blocks publishing.
    assert report["publishable"] and report["instance_status"] == "not_checked"


def test_abstract_parents_are_not_flagged(client):
    draft = client.post(ROOT + "/sessions", json={}).json()["draft"]
    kind = draft["object_types"][0]
    parent = {
        **kind,
        "id": str(uuid4()),
        "display_name": "故事页柜",
        "name": "storybook_cabinet",
        "extends": None,
        "title_property_id": None,
    }
    child = {
        **kind,
        "id": str(uuid4()),
        "display_name": "虚构阅览柜",
        "name": "storybook_reading_cabinet",
        "extends": parent["id"],
        "title_property_id": None,
    }
    draft["object_types"] += [parent, child]
    report = add_definition_warnings(
        {"errors": [], "warnings": [], "publishable": True},
        OntologyDraft.model_validate(draft),
    )
    flagged = " ".join(w["message"] for w in report["warnings"])
    assert "故事页柜" not in flagged and "虚构阅览柜" in flagged
