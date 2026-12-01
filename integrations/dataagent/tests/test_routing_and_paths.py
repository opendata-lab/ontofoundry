"""Routing entries, mandatory scope confirmation and run-path helpers, offline."""

import importlib
import json
import re
import shlex
import subprocess
import sys

from test_stepwise_workflow import BASE, KIT, SKILL, invoke, prepare, write_json

init_workflow = importlib.import_module("init_workflow")
read_input = importlib.import_module("read_input")
show_example = importlib.import_module("show_example")
SKILLS = BASE / "skills"
LINK = re.compile(r"\]\(([^)]+\.md)\)")


def kit_parts():
    """Types, links and datasets/mappings from the fixed kit, as three fragments."""
    return [json.loads((KIT / f"{n}.json").read_bytes()) for n in ("01", "02", "03")]


def test_entries_only_route_and_every_linked_step_exists():
    for name in ("ontology-discovery", "entity-extraction", "semantic-grounding"):
        entry = SKILLS / name / "SKILL.md"
        assert len(entry.read_bytes()) <= 1100
        links = LINK.findall(entry.read_text())
        assert links and all(link.startswith("references/steps/") for link in links)
        for link in links:
            # A step lives in the skill or in shared (copied into every package).
            assert (SKILLS / name / link).is_file() or (SKILL / link).is_file(), link


def test_step_files_link_to_files_that_exist_after_packaging():
    for step in [*SKILLS.glob("*/references/steps/*.md"), *SKILL.glob("references/steps/*.md")]:
        skill_dir = step.parents[2] if step.parents[2].parent == SKILLS else None
        for link in LINK.findall(step.read_text()):
            candidates = [(step.parent / link).resolve()]
            # Shared files are merged into each skill's references/ on packaging.
            candidates.append((SKILL / "references/steps" / link).resolve())
            if skill_dir:
                candidates.append((SKILL / "references" / (step.parent / link).resolve().relative_to(skill_dir / "references")).resolve())
            for name in ("ontology-discovery", "entity-extraction"):
                candidates.append((SKILLS / name / "references/steps" / link).resolve())
            assert any(c.is_file() for c in candidates), f"{step.name} → {link}"


def test_scope_is_confirmed_before_any_proposal_on_every_path():
    discovery = (SKILLS / "ontology-discovery/SKILL.md").read_text()
    plan = (SKILLS / "ontology-discovery/references/steps/plan.md").read_text()
    extraction = (SKILLS / "entity-extraction/SKILL.md").read_text()
    agent = (BASE / "agents/agent_ontofoundry.md").read_text().split("系统提示词：", 1)[1]
    # The scope is approved inside the run through the plan card.
    assert "获批准" in discovery and "ExitPlanMode" in plan and "AskUserQuestion" in plan
    # Named things are instances shown as examples, never their own types.
    assert "具名的具体事物" in plan and "例子" in plan
    assert "不定关系、属性" in plan and "第 3 轮前定稿" in plan
    assert "获批准前不写定义或实例" in extraction
    assert "新概念先交计划，批准后写提案" in agent


def test_protocol_templates_show_concepts_with_examples():
    entities = json.loads((SKILL / "references/examples/protocol/entities.json").read_bytes())
    assert any(item.get("examples") for item in entities["items"])


def test_init_prints_this_runs_paths_and_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads/fictional.md").write_text("澄页图书馆\n")
    pack = write_json(tmp_path / "uploads/pack.json", {
        "result_file": "output/result.json",
        "context_file": "uploads/context.json", "schema_file": "uploads/schema.json",
        "tables_file": "uploads/tables.json", "materials": [{"id": "m", "path": "uploads/fictional.md", "lines": 1}],
    })
    assert invoke(monkeypatch, init_workflow, "--work-pack", "uploads/pack.json") == 0
    out = capsys.readouterr().out
    for text in ("uploads/fictional.md", "output/result.json", "uploads/tables.json",
                 "prepare_result.py --work-pack uploads/pack.json modeling/parts/", "modeling/tmp/", "/tmp",
                 "references/examples/protocol/entities.json",
                 "references/examples/protocol/issues.json"):
        assert text in out, text
    assert (tmp_path / "modeling/tmp").is_dir() and (tmp_path / "output").is_dir()
    assert pack.is_file()


def test_init_works_from_another_folder_and_lists_inputs(tmp_path, monkeypatch, capsys):
    workspace, skill = tmp_path / "workspace", tmp_path / "skill"
    (workspace / "uploads").mkdir(parents=True)
    skill.mkdir()
    write_json(workspace / "uploads/pack.json", {
        "result_file": "output/result.json",
        "materials": [{"id": "m-1", "path": "uploads/fictional.md", "lines": 21}],
        "tables_file": "uploads/tables.json",
    })
    write_json(workspace / "uploads/tables.json", {"tables": [
        {"key": "t1", "table_name": "orders", "comment": "订单", "primary_key": ["order_no"], "columns": [{"name": "order_no"}]}]})
    monkeypatch.chdir(skill)  # e.g. the read-only skill folder
    assert invoke(monkeypatch, init_workflow, "--work-pack", str(workspace / "uploads/pack.json")) == 0
    out = capsys.readouterr().out
    assert (workspace / "modeling/parts").is_dir() and not (skill / "modeling").exists()
    for text in ("uploads/fictional.md（id m-1，21 行）", "关联表 1 张", "t1 orders 订单 · PK order_no · 1 列"):
        assert text in out, text
    assert "MCP 访问文件只供 prepare_result 使用" in out


def test_prepare_takes_the_work_pack_short_names_and_default_parts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    types, links, datasets = kit_parts()
    items = types + links + datasets
    pack = write_json(tmp_path / "pack.json", {"result_file": "output/result.json"})
    parts = tmp_path / "modeling/parts"
    parts.mkdir(parents=True)
    write_json(parts / "01-types.json", types)
    write_json(parts / "02-links.json", links)
    write_json(parts / "03-mappings.json", datasets)
    assert invoke(monkeypatch, prepare, "--work-pack", pack) == 0
    default = (tmp_path / "output/result.json").read_bytes()
    # A stored batch moves its fragments away so no later merge resubmits them.
    assert not list(parts.glob("*.json"))
    assert len(list((tmp_path / "modeling/submitted/unknown/parts").glob("*.json"))) == 3
    write_json(parts / "01-types.json", types)
    write_json(parts / "02-links.json", links)
    write_json(parts / "03-mappings.json", datasets)
    assert invoke(monkeypatch, prepare, "--work-pack", pack, "01", "02", "03-mappings") == 0
    assert (tmp_path / "output/result.json").read_bytes() == default
    assert json.loads(default)["items"] == items


def test_wrong_arguments_and_stdin_print_the_correct_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert invoke(monkeypatch, prepare, "--work-pack", "pack.json", "-") == 2
    assert "先写到 modeling/parts/" in capsys.readouterr().out
    script = SKILL / "scripts/prepare_result.py"
    result = subprocess.run([sys.executable, script, "--work-pack", "uploads/pack.json", "--bogus", "01"],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 2
    assert "参数错误" in result.stdout and "prepare_result.py --work-pack uploads/pack.json modeling/parts/" in result.stdout


def test_missing_material_lists_what_exists(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads/real.md").write_text("x\n")
    assert invoke(monkeypatch, read_input, "uploads/missing.md") == 1
    out = capsys.readouterr().out
    assert "错误 [FILE_NOT_FOUND]：工作区文件 uploads/missing.md 不存在" in out and "real.md" in out


def fictional_tables(count, columns=40):
    def table(n):
        return {"key": f"t{n}", "table": f"ledger.shelf_{n}", "kind": "table", "connection": "澄页只读库",
                "dialect": "mysql", "comment": "书架", "connection_id": "c1", "schema_name": "ledger",
                "table_name": f"shelf_{n}", "primary_key": ["shelf_no"], "foreign_keys": [],
                "columns": [{"name": f"col_{i}", "type": "varchar(64)", "nullable": True, "comment": "书架说明字段"}
                            for i in range(columns)]}
    return {"tables": [table(n) for n in range(1, count + 1)]}


def test_init_prints_search_instead_of_reading_all_tables(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    write_json(tmp_path / "uploads/tables.json", fictional_tables(90))
    write_json(tmp_path / "uploads/pack.json", {"tables_file": "uploads/tables.json", "result_file": "output/r.json"})
    assert invoke(monkeypatch, init_workflow, "--work-pack", "uploads/pack.json") == 0
    out = capsys.readouterr().out
    assert "--search-tables" in out and "--tables " not in out
    # Only one example describe for planned candidates, never a batch over every table.
    describes = [line for line in out.splitlines() if "--describe-tables" in line]
    assert len(describes) == 1 and "t1,t3" in describes[0] and "t90" not in describes[0]
    # Every table gets one bounded line instead (design 2026-11-15 MS-05).
    listed = [line for line in out.splitlines() if line.startswith("  t") or line.startswith("  …其余")]
    assert listed and len("\n".join(listed).encode()) <= 6200
    assert "python、cat、grep" in out


def test_empty_table_search_over_many_tables_asks_for_keywords(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write_json(tmp_path / "tables.json", fictional_tables(31, columns=2))
    assert invoke(monkeypatch, read_input, "tables.json", "--search-tables") == 1
    out = capsys.readouterr().out
    assert "KEYWORDS_NEEDED" in out and "31 张" in out and "[ref: t" not in out
    # Filters or a small table set still browse without keywords.
    assert invoke(monkeypatch, read_input, "tables.json", "--search-tables", "--schema", "ledger") == 0
    write_json(tmp_path / "few.json", fictional_tables(30, columns=2))
    assert invoke(monkeypatch, read_input, "few.json", "--search-tables") == 0


def test_init_prints_outline_commands_for_structured_materials(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads/a.json").write_text("{}", encoding="utf-8")
    (tmp_path / "uploads/b.csv").write_text("x\n1\n", encoding="utf-8")
    (tmp_path / "uploads/c.md").write_text("# t\n", encoding="utf-8")
    materials = [{"id": "x", "path": "uploads/a.json"}, {"id": "y", "path": "uploads/b.csv"}, {"id": "z", "path": "uploads/c.md"}]
    write_json(tmp_path / "uploads/pack.json", {"materials": materials, "result_file": "output/r.json"})
    assert invoke(monkeypatch, init_workflow, "--work-pack", "uploads/pack.json") == 0
    out = capsys.readouterr().out
    assert "uploads/a.json --outline --ref m1" in out and "uploads/b.csv --outline --ref m2" in out
    assert "c.md --outline" not in out


def test_table_keys_accept_commas_or_spaces(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write_json(tmp_path / "tables.json", fictional_tables(3, columns=2))
    assert invoke(monkeypatch, read_input, "tables.json", "--tables", "t1", "t2,t3") == 0
    out = capsys.readouterr().out
    assert all(f"[ref: t{n}]" in out for n in (1, 2, 3))


def test_prepare_reports_refs_another_fragment_already_defines(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    types, _, datasets = kit_parts()
    pack = write_json(tmp_path / "pack.json", {"result_file": "output/result.json"})
    parts = tmp_path / "modeling/parts"
    parts.mkdir(parents=True)
    write_json(parts / "01-types.json", types)
    write_json(parts / "03-datasets.json", [{**datasets[0], "client_ref": types[0]["client_ref"]}])
    assert invoke(monkeypatch, prepare, "--work-pack", pack) == 1
    out = capsys.readouterr().out
    assert "不重复的 client_ref" in out and "modeling/parts/03-datasets.json#/0" in out
    assert not (tmp_path / "output/result.json").exists()


def test_a_table_too_wide_for_one_read_has_exact_continuation(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write_json(tmp_path / "tables.json", fictional_tables(1, columns=200))
    args, seen = ["tables.json", "--describe-tables", "t1"], []
    while args:
        assert invoke(monkeypatch, read_input, *args) == 0
        out = capsys.readouterr().out
        assert len(out.encode()) <= read_input.LIMIT
        seen += re.findall(r"\[ref: t1\.(col_\d+)\]", out)
        commands = [line.split("续读：", 1)[1] for line in out.splitlines() if "续读：" in line]
        args = shlex.split(commands[0])[2:] if commands else None
    assert seen == [f"col_{n}" for n in range(200)]


def test_show_example_names_the_kit_part_for_a_kind(capsys, monkeypatch):
    show_example = importlib.import_module("show_example")
    assert invoke(monkeypatch, show_example, "link_type") == 1
    assert "--part 02" in capsys.readouterr().out


def test_errors_say_why_and_name_valid_pointer_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.md").write_text("首行\n末行")
    assert invoke(monkeypatch, read_input, "notes.md", "--start", "50") == 1
    assert "共 2 行" in capsys.readouterr().out
    (tmp_path / "bad.json").write_text('{"a": 1,\n "b": }')
    assert invoke(monkeypatch, read_input, "bad.json", "--pointer", "/a") == 1
    assert "错误 [JSON_INVALID]：bad.json 第 2 行" in capsys.readouterr().out
    (tmp_path / "ok.json").write_text('{"items": [1, 2, 3]}')
    assert invoke(monkeypatch, read_input, "ok.json", "--pointer", "/items/7") == 1
    assert "--outline" in capsys.readouterr().out


def test_commands_name_scripts_without_climbing_out_of_the_workspace(tmp_path, monkeypatch):
    runpaths = importlib.import_module("runpaths")
    monkeypatch.chdir(tmp_path)
    # The skill lives outside this workspace: its own path, never "../".
    printed = runpaths.command("prepare_result.py", "--work-pack", "uploads/pack.json", "01")
    assert ".." not in printed and str(runpaths.SKILL_DIR.resolve()) in printed
    # A placeholder left in is quoted, so Bash never reads it as a redirect.
    assert runpaths.command("read_input.py", "<材料路径>").endswith(" '<材料路径>'")
    monkeypatch.setattr(sys, "argv", ["prepare_result.py", "--work-pack", "uploads/pack.json"])
    assert runpaths.command("show_element.py", "--work-pack", "<工作包>", "x").endswith(" --work-pack uploads/pack.json x")


def test_long_lines_are_bounded_and_broken_json_suggests_valid_source_range(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "one.md").write_text("澄页" * 4000)
    assert invoke(monkeypatch, read_input, "one.md") == 0
    out = capsys.readouterr().out
    assert "超长内容已截断" in out and len(out.encode()) <= read_input.LIMIT
    (tmp_path / "bad.json").write_text('{"a":\n}')
    assert invoke(monkeypatch, read_input, "bad.json", "--pointer", "/a") == 1
    assert "--end 2" in capsys.readouterr().out


def test_facts_method_belongs_to_entity_extraction_on_both_routes():
    discovery = (SKILLS / "ontology-discovery/references/steps/extract.md").read_text()
    facts = (SKILLS / "entity-extraction/references/steps/facts.md").read_text()
    assert "entity-extraction/references/extract-facts.md" in discovery
    assert "实例抽取技能 entity-extraction" in facts
    assert "不在 ontology-discovery" in discovery and "不在 ontology-discovery" in facts


def _init(tmp_path, monkeypatch, capsys, token, resume=None, *extra):
    run = {"run_token": token, **({"resume": {"previous_run_token": resume}} if resume else {})}
    write_json(tmp_path / "uploads/pack.json", {"run": run})
    assert invoke(monkeypatch, init_workflow, "--work-pack", "uploads/pack.json", *extra) == 0
    return capsys.readouterr().out


def _work(tmp_path):
    write_json(tmp_path / "modeling/parts/01-types.json", [{"operation": "create"}, {"operation": "create"}])
    write_json(tmp_path / "modeling/entities.json", {"items": []})
    write_json(tmp_path / "modeling/checks/latest-content-check.json", {"source": "platform", "errors": [{"message": "x"}]})


def test_the_same_run_keeps_its_work_and_a_new_run_archives_all_of_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    _work(tmp_path)
    # The same run again (repairs happen inside the run): everything stays.
    out = _init(tmp_path, monkeypatch, capsys, "first")
    assert "PREVIOUS_PARTS_MOVED" not in out and "PREVIOUS_WORK_KEPT" not in out
    assert (tmp_path / "modeling/parts/01-types.json").exists()
    # A new run that is not a continuation: parts, checks, plan, notes and scope move together.
    out = _init(tmp_path, monkeypatch, capsys, "second")
    assert "PREVIOUS_PARTS_MOVED" in out and "modeling/previous/first" in out
    assert not list((tmp_path / "modeling/parts").glob("*.json"))
    assert not (tmp_path / "modeling/entities.json").exists()
    for kept in ("parts/01-types.json", "entities.json", "checks/latest-content-check.json", "plan.md", "notes.md"):
        assert (tmp_path / "modeling/previous/first" / kept).exists(), kept
    # Fresh templates are written for the new run.
    assert (tmp_path / "modeling/plan.md").exists() and (tmp_path / "modeling/notes.md").exists()


def test_a_continuation_keeps_the_work_and_prints_what_is_there(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    _work(tmp_path)
    out = _init(tmp_path, monkeypatch, capsys, "second", "first")
    assert "PREVIOUS_WORK_KEPT" in out and "resume.md" in out
    assert "01-types.json：2 条" in out and "1 个错误" in out and "entities.json：有" in out
    assert (tmp_path / "modeling/parts/01-types.json").exists()
    assert (tmp_path / "modeling/.run_token").read_text() == "second"
    # Initialising the continued run again keeps it (same token now).
    assert "PREVIOUS_PARTS_MOVED" not in _init(tmp_path, monkeypatch, capsys, "second", "first")
    assert (tmp_path / "modeling/parts/01-types.json").exists()


def test_an_approved_plan_continues_to_extraction_not_resume(tmp_path, monkeypatch, capsys):
    # The plan round wrote only plan.md and notes.md; approval arrives as a new run.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    (tmp_path / "modeling/plan.md").write_text("场景：全量\n工作包：uploads/old-pack.json\n")
    out = _init(tmp_path, monkeypatch, capsys, "second", "first")
    assert "PLAN_KEPT" in out and "extract.md" in out
    assert "PREVIOUS_WORK_KEPT" not in out and "resume.md" not in out
    assert "工作包：uploads/pack.json" in (tmp_path / "modeling/plan.md").read_text()
    # Once a fragment exists, the same chain is a real resume.
    write_json(tmp_path / "modeling/parts/01-types.json", [])
    assert "PREVIOUS_WORK_KEPT" in _init(tmp_path, monkeypatch, capsys, "third", "second")


def test_a_resume_naming_another_run_does_not_keep_the_work(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    _work(tmp_path)
    assert "PREVIOUS_PARTS_MOVED" in _init(tmp_path, monkeypatch, capsys, "third", "second")
    assert not list((tmp_path / "modeling/parts").glob("*.json"))


def test_restart_archives_kept_work(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    _work(tmp_path)
    _init(tmp_path, monkeypatch, capsys, "second", "first")
    out = _init(tmp_path, monkeypatch, capsys, "second", "first", "--restart")
    assert "PREVIOUS_PARTS_MOVED" in out
    assert not list((tmp_path / "modeling/parts").glob("*.json"))


def test_resume_matches_any_run_of_the_chain_and_points_the_plan_at_this_run(tmp_path, monkeypatch, capsys):
    # Run 2 failed before it initialised: the files still carry run 1's token.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    _work(tmp_path)
    (tmp_path / "modeling/plan.md").write_text("场景：全量\n工作包：uploads/old-pack.json\n")
    write_json(tmp_path / "uploads/pack.json", {"run": {"run_token": "third", "resume": {
        "previous_run_token": "second", "previous_run_tokens": ["first", "second"]}}})
    assert invoke(monkeypatch, init_workflow, "--work-pack", "uploads/pack.json") == 0
    out = capsys.readouterr().out
    assert "PREVIOUS_WORK_KEPT" in out and (tmp_path / "modeling/parts/01-types.json").exists()
    assert "工作包：uploads/pack.json" in (tmp_path / "modeling/plan.md").read_text()


def test_resume_summary_shows_kinds_and_first_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    write_json(tmp_path / "modeling/parts/04-metrics-rules.json", [{"target_kind": "metric"}, {"target_kind": "rule"}])
    write_json(tmp_path / "modeling/checks/latest-content-check.json", {"source": "platform", "errors": [
        {"message": "错误 [MAPPING_COLUMN]：列 pay_amt 不存在"}, {"message": "e2"}, {"message": "e3"}, {"message": "e4"}]})
    out = _init(tmp_path, monkeypatch, capsys, "second", "first")
    assert "metric 1" in out and "rule 1" in out
    assert "列 pay_amt 不存在" in out and "e3" in out and "e4" not in out


def test_restart_files_the_earlier_runs_work_under_its_own_token_in_a_new_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    _work(tmp_path)
    (tmp_path / "modeling/previous/first").mkdir(parents=True)
    _init(tmp_path, monkeypatch, capsys, "second", "first")
    out = _init(tmp_path, monkeypatch, capsys, "second", "first", "--restart")
    assert "modeling/previous/first-2" in out
    assert (tmp_path / "modeling/previous/first-2/parts/01-types.json").exists()


def test_request_materials_are_labelled_not_to_be_read(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    write_json(tmp_path / "uploads/pack.json", {"run": {"run_token": "first"}, "materials": [
        {"id": "m-req", "path": "uploads/req.md", "lines": 1, "from_request": True},
        {"id": "m-doc", "path": "uploads/doc.md", "lines": 30}]})
    assert invoke(monkeypatch, init_workflow, "--work-pack", "uploads/pack.json") == 0
    out = capsys.readouterr().out
    assert "用户消息原文：uploads/req.md" in out and "不必再读" in out
    assert "材料：uploads/doc.md" in out


def test_incremental_guide_includes_the_update_example(capsys, monkeypatch):
    assert invoke(monkeypatch, show_example, "--incremental-guide") == 0
    out = capsys.readouterr().out
    assert "update.json" in out and len(out.encode()) <= show_example.LIMIT


def test_notes_template_sets_no_byte_target():
    # A "≤2 KB" target made a real run spend five calls trimming bytes.
    assert "KB" not in (SKILLS.parent / "shared/scripts/init_workflow.py").read_text().split("notes.md")[1][:200]


def test_extract_reading_comes_in_two_pages_below_the_inline_limit(capsys, monkeypatch):
    for page in ("1", "2"):
        assert invoke(monkeypatch, show_example, "--extract", page) == 0
        out = capsys.readouterr().out
        assert len(out.encode()) < 16 * 1024
        if page == "1":
            assert "principles.md" in out and "guide.md" in out and "values.json" in out and "01.json" in out
            assert "--extract 2" in out
        else:
            assert "03.json" in out and "05.json" in out


def test_table_search_matches_any_word_and_ranks_by_matches(tmp_path, monkeypatch, capsys):
    # A request lists many business words; no table holds them all (seen in a real run).
    tables = {"tables": [
        {"key": "t1", "table": "dw.story_stage", "connection": "c", "connection_id": "c1", "dialect": "mysql",
         "schema_name": "dw", "table_name": "story_stage", "kind": "table", "comment": "需求阶段时长",
         "primary_key": [], "foreign_keys": [], "columns": [{"name": "dept_id", "type": "varchar", "nullable": True, "comment": "部门"}]},
        {"key": "t2", "table": "dw.org_user", "connection": "c", "connection_id": "c1", "dialect": "mysql",
         "schema_name": "dw", "table_name": "org_user", "kind": "table", "comment": "用户",
         "primary_key": [], "foreign_keys": [], "columns": [{"name": "user_id", "type": "varchar", "nullable": True, "comment": ""}]},
        {"key": "t3", "table": "dw.ext_source", "connection": "c", "connection_id": "c1", "dialect": "mysql",
         "schema_name": "dw", "table_name": "ext_source", "kind": "table", "comment": "",
         "primary_key": [], "foreign_keys": [], "columns": [{"name": "payload", "type": "string", "nullable": True, "comment": ""}]},
    ]}
    write_json(tmp_path / "tables.json", tables)
    monkeypatch.chdir(tmp_path)
    assert invoke(monkeypatch, read_input, "tables.json", "--search-tables", "需求 阶段 部门 用户 人员") == 0
    out = capsys.readouterr().out
    assert out.index("[ref: t1]") < out.index("[ref: t2]") and "[ref: t3]" not in out


def test_what_the_agent_derived_in_tmp_is_kept_listed_and_archived_with_the_run(tmp_path, monkeypatch, capsys):
    """LM-02: a digest written to modeling/tmp/ survives a timeout and is offered first."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    (tmp_path / "modeling/plan.md").write_text("场景：全量\n")
    write_json(tmp_path / "modeling/tmp/digest.json", {"concepts": 29})
    out = _init(tmp_path, monkeypatch, capsys, "second", "first")
    assert "PLAN_KEPT" in out and "modeling/tmp/" in out and "digest.json" in out
    # An approved plan goes on to extraction: no resume heading that routes to resume.md.
    assert "已保留其成果" not in out
    assert (tmp_path / "modeling/tmp/digest.json").exists()
    # A run that is not a continuation archives it with the rest.
    out = _init(tmp_path, monkeypatch, capsys, "other")
    assert "PREVIOUS_PARTS_MOVED" in out
    assert (tmp_path / "modeling/previous/second/tmp/digest.json").exists()
    assert not (tmp_path / "modeling/tmp/digest.json").exists()


def test_a_stored_batch_moves_tmp_away_with_the_parts(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for folder in ("modeling/parts", "modeling/tmp"):
        (tmp_path / folder).mkdir(parents=True)
    write_json(tmp_path / "modeling/parts/01-types.json", [])
    write_json(tmp_path / "modeling/tmp/digest.json", {})
    prepare.archive_submitted({"run": {"run_token": "done"}})
    assert (tmp_path / "modeling/submitted/done/tmp/digest.json").exists()
    assert not (tmp_path / "modeling/tmp/digest.json").exists()


def test_resume_shows_what_notes_say_is_still_to_write(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    _init(tmp_path, monkeypatch, capsys, "first")
    write_json(tmp_path / "modeling/parts/01-types.json", [{"operation": "create"}])
    (tmp_path / "modeling/notes.md").write_text("已完成：01–03\n待补：03b、04 的 20 个指标\n")
    out = _init(tmp_path, monkeypatch, capsys, "second", "first")
    assert "PREVIOUS_WORK_KEPT" in out and "notes 待补：待补：03b、04 的 20 个指标" in out


def test_backup_and_test_tables_are_listed_after_the_real_ones():
    import table_summary

    tables = [{"key": f"t{i}", "table_name": name, "columns": []} for i, name in enumerate(
        ["deprecated_orders", "orders_bak", "orders_20250613", "test_orders", "orders", "stores"], 1)]
    lines = table_summary.summary_lines(tables)
    order = [line.split()[1] for line in lines]
    assert order[:2] == ["orders", "stores"] and set(order[2:]) == {"deprecated_orders", "orders_bak", "orders_20250613", "test_orders"}


def test_init_and_skill_print_runnable_no_changes_command(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    out = _init(tmp_path, monkeypatch, capsys, "qa-turn")
    assert "prepare_result.py --work-pack uploads/pack.json --no-changes" in out
    discovery = (SKILLS / "ontology-discovery/SKILL.md").read_text()
    assert "prepare_result.py --work-pack <工作包> --no-changes" in discovery
