"""Standalone distribution, install script, and grounding schema tests, offline."""

import json
import os
import re
import subprocess
from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile

import pytest
from build_packages import RETIRED_ZIPS, SKILLS, build
from jsonschema import Draft202012Validator, FormatChecker

BASE = Path(__file__).resolve().parents[1]
LINK_RE = re.compile(r"\]\(([^)]+)\)")
FORBIDDEN_MODELING_TOKENS = (
    "init_workflow.py",
    "prepare_result.py",
    "read_input.py",
    "show_element.py",
    "show_example.py",
    "expand_tables.py",
    "table_format.py",
    "extract-kit",
    "work-pack",
    "ontology-discovery",
    "entity-extraction",
)


@pytest.fixture(scope="module")
def packages(tmp_path_factory):
    destination = tmp_path_factory.mktemp("distribution")
    build(destination)
    return destination


def _assert_all_relative_links_resolve(skill_root: Path):
    docs = [skill_root / "SKILL.md", *(skill_root / "references").rglob("*.md")]
    for document in docs:
        for target in LINK_RE.findall(document.read_text(encoding="utf-8")):
            if "://" in target:
                continue
            resolved = (document.parent / target.split("#", 1)[0]).resolve()
            assert resolved.is_relative_to(skill_root.resolve()) and resolved.exists(), (
                document,
                target,
            )


def test_build_produces_two_skill_zips_and_plugin_archive(packages):
    expected = {
        "ontology-modeling.zip",
        "semantic-grounding.zip",
        "ontofoundry-dataagent-plugin.zip",
    }
    assert {path.name for path in packages.glob("*.zip")} == expected


def test_build_removes_retired_skill_zips(tmp_path):
    for retired in RETIRED_ZIPS:
        (tmp_path / retired).write_bytes(b"stale-zip")
    build(tmp_path)
    remaining = {path.name for path in tmp_path.glob("*.zip")}
    assert remaining == {
        "ontology-modeling.zip",
        "semantic-grounding.zip",
        "ontofoundry-dataagent-plugin.zip",
    }
    for retired in RETIRED_ZIPS:
        assert not (tmp_path / retired).exists()


def test_modeling_skill_package_is_pure_markdown_method(packages, tmp_path):
    with ZipFile(packages / "ontology-modeling.zip") as archive:
        names = archive.namelist()
        assert all(path.startswith("ontology-modeling/") for path in names)
        assert not any(
            "/scripts/" in path
            or path.endswith((".py", "output-schema.json"))
            or "/extract-kit/" in path
            or "/steps/" in path
            or "/tests/" in path
            or "__pycache__" in path
            for path in names
        ), names
        archive.extractall(tmp_path)

    skill = tmp_path / "ontology-modeling"
    assert not skill.is_symlink()
    for shared_file in ("LICENSE", "NOTICE", "PROVENANCE.md"):
        assert (skill / shared_file).read_bytes() == (BASE / "shared" / shared_file).read_bytes()
    _assert_all_relative_links_resolve(skill)

    combined_text = "\n".join(
        doc.read_text(encoding="utf-8")
        for doc in [skill / "SKILL.md", *(skill / "references").rglob("*.md")]
    )
    for required in (
        "计划卡",
        "AskUserQuestion",
        "先不执行",
        "auto_timeout",
        "list_changes",
        "人工担保证据",
        "snapshot_date_column",
        "显式导入",
        "学生选课",
        "many_to_many",
        "mapping_table",
        "不需要中间表",
    ):
        assert required in combined_text, required
    for forbidden in FORBIDDEN_MODELING_TOKENS:
        assert forbidden not in combined_text, forbidden


def test_question_answering_package_is_self_contained(packages, tmp_path):
    with ZipFile(packages / "semantic-grounding.zip") as archive:
        names = archive.namelist()
        assert all(path.startswith("semantic-grounding/") for path in names)
        assert not any(
            path.startswith(
                (
                    "semantic-grounding/scripts/",
                    "semantic-grounding/references/examples/",
                    "semantic-grounding/references/extract-kit/",
                )
            )
            for path in names
        )
        assert {
            "semantic-grounding/SKILL.md",
            "semantic-grounding/output-schema.json",
            "semantic-grounding/LICENSE",
            "semantic-grounding/NOTICE",
            "semantic-grounding/PROVENANCE.md",
            "semantic-grounding/references/steps/ground.md",
            "semantic-grounding/references/steps/answer.md",
        } <= set(names)
        archive.extractall(tmp_path)

    _assert_all_relative_links_resolve(tmp_path / "semantic-grounding")


def grounding():
    uid = "22222222-2222-4222-8222-222222222222"
    return {
        "workspace_id": uid,
        "version_id": uid,
        "question": "星河电子近三个月的采购金额",
        "metrics": [{"id": uid, "display_name": "采购金额"}],
        "object_types": [{"id": uid, "display_name": "供应商"}],
        "entities": [
            {
                "mention": "星河电子",
                "object_type_id": uid,
                "status": "MATCHED",
                "entity_ref": uid,
                "display": "星河电子有限公司",
                "match": "name_contains",
            }
        ],
        "filters": [{"property_id": uid, "operator": "eq", "value_from": "entities[0]"}],
        "time_range": {
            "text": "近三个月",
            "field": {"dataset_id": uid, "column": "order_date"},
        },
        "unresolved": [],
        "clarification": None,
    }


def test_grounding_ids_and_ambiguous_clarification():
    schema = json.loads((BASE / "skills/semantic-grounding/output-schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    result = grounding()
    assert validator.is_valid(result)
    for path, field in [
        ("metrics", "id"),
        ("object_types", "id"),
        ("entities", "object_type_id"),
        ("filters", "property_id"),
    ]:
        invalid = deepcopy(result)
        del invalid[path][0][field]
        assert not validator.is_valid(invalid)
    result["entities"][0].update(
        status="AMBIGUOUS", entity_ref=None, display=None, match=None
    )
    for question in (None, ""):
        result["clarification"] = question
        assert not validator.is_valid(result)
    result["clarification"] = "是星河电子有限公司，还是星河电子终端有限公司？"
    assert validator.is_valid(result)
    result["filters"][0]["value"] = "重复条件"
    assert not validator.is_valid(result)


def test_plugin_manifest_and_install_script(packages, tmp_path):
    with ZipFile(packages / "ontofoundry-dataagent-plugin.zip") as archive:
        archive.extractall(tmp_path)
    root = tmp_path / "ontofoundry-dataagent"
    raw_manifest = (root / "plugin.json").read_text(encoding="utf-8")
    manifest = json.loads(raw_manifest)

    assert [entry["name"] for entry in manifest["skills"]] == list(SKILLS)
    assert manifest["minimum_platform_version"]
    assert "运行级 MCP" not in raw_manifest and "修正轮次" not in raw_manifest

    services = {svc["name"]: svc for svc in manifest["mcp_services"]}
    assert services["OntoFoundry"]["tools"] == [
        "search_ontology",
        "get_ontology",
        "search_objects",
        "get_object",
        "resolve_entity",
    ]
    assert services["OpenDataWorks"]["tools"] == ["odw_query_readonly"]
    assert services["OntoFoundry Modeling"]["url_template"].endswith("/api/v1/mcp/modeling")
    assert "ONTOFOUNDRY_MODELING_MCP_TOKEN" in services["OntoFoundry Modeling"]["authentication"]
    assert services["OntoFoundry Modeling"]["tools"] == [
        "list_changes",
        "list_tables",
        "describe_tables",
        "read_material",
        "search_elements",
        "get_element",
        "apply_changes",
        "add_objects_from_tables",
    ]

    agents = {agent["name"]: agent for agent in manifest["agents"]}
    assert agents["agent_ontofoundry"]["skills"] == ["ontology-modeling"]
    assert agents["agent_ontofoundry"]["max_turns"] == 80
    assert agents["agent_ontofoundry"]["plan_timeout_action"] == "park"
    assert agents["agent_ontofoundry_qa"]["skills"] == ["semantic-grounding"]
    assert agents["agent_ontofoundry_qa"]["mcp_services"] == ["OntoFoundry", "OpenDataWorks"]

    target = tmp_path / "installed with spaces"
    env = {**os.environ, "SKILLS_ROOT_DIR": str(target)}
    command = ["sh", str(root / "install.sh")]
    installed = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, check=False)
    assert installed.returncode == 0, installed.stderr.decode()
    assert {p.name for p in target.iterdir()} == set(SKILLS)
    stdout = installed.stdout.decode()
    assert "管理员后续步骤" in stdout and "/api/v1/mcp/modeling" in stdout
    assert (target / "ontology-modeling/references/principles.md").is_file()
    assert not (target / "ontology-modeling/scripts").exists()
    assert (target / "semantic-grounding/output-schema.json").is_file()

    # Validate the entire source before copying anything into a fresh destination.
    (root / "skills/ontology-modeling/references/principles.md").unlink()
    env["SKILLS_ROOT_DIR"] = str(tmp_path / "invalid-install")
    failed = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, check=False)
    assert failed.returncode != 0 and not Path(env["SKILLS_ROOT_DIR"]).exists()
