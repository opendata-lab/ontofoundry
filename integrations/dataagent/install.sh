#!/bin/sh
# Install only self-contained skills; external registration remains an admin task.
set -eu
PACKAGE_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
: "${SKILLS_ROOT_DIR:?请设置 SKILLS_ROOT_DIR 为 DataAgent 技能根目录}"

validate_skill() {
    skill_dir=$1
    for file in SKILL.md LICENSE NOTICE PROVENANCE.md; do
        [ -f "$skill_dir/$file" ] || { echo "缺少文件：$skill_dir/$file" >&2; exit 1; }
    done
    [ ! -e "$skill_dir/tests" ] && [ ! -e "$skill_dir/scripts" ] && [ ! -e "$skill_dir/offline_budget.py" ] || {
        echo "技能包误含脚本、测试或离线预算：$skill_dir" >&2; exit 1;
    }
    case "$(basename "$skill_dir")" in
        ontology-modeling)
            [ ! -e "$skill_dir/output-schema.json" ] || {
                echo "建模技能不应包含 output-schema.json：$skill_dir" >&2; exit 1;
            }
            for file in references/principles.md references/types-and-links.md \
                references/tables-and-mappings.md references/metrics-and-rules.md \
                references/instances.md; do
                [ -f "$skill_dir/$file" ] || { echo "缺少建模方法文件：$skill_dir/$file" >&2; exit 1; }
            done
            ;;
        semantic-grounding)
            for file in output-schema.json references/steps/ground.md references/steps/answer.md; do
                [ -f "$skill_dir/$file" ] || { echo "缺少问数文件：$skill_dir/$file" >&2; exit 1; }
            done
            ;;
        *)
            echo "未知技能目录：$skill_dir" >&2; exit 1
            ;;
    esac
}

for skill in ontology-modeling semantic-grounding; do
    validate_skill "$PACKAGE_ROOT/skills/$skill"
done
mkdir -p "$SKILLS_ROOT_DIR"
for skill in ontology-modeling semantic-grounding; do
    # Merge copies keep installation limited to the two named skill directories.
    mkdir -p "$SKILLS_ROOT_DIR/$skill"
    cp -R "$PACKAGE_ROOT/skills/$skill/." "$SKILLS_ROOT_DIR/$skill/"
    validate_skill "$SKILLS_ROOT_DIR/$skill"
    echo "已安装：$SKILLS_ROOT_DIR/$skill"
done
cat <<'STEPS'
管理员后续步骤（脚本不连接后台、不重启、不删除旧技能）：
1. 备份并移走旧 ontology-discovery、entity-extraction 目录；确认平台已配置 ONTOFOUNDRY_MODELING_MCP_TOKEN，启动两边服务。
2. 按 plugin.json 在 DataAgent 管理后台登记建模 MCP（<ONTOFOUNDRY_BASE_URL>/api/v1/mcp/modeling，令牌为 ONTOFOUNDRY_MODELING_MCP_TOKEN）并核对 8 个工具。
3. 已有 agent_ontofoundry 改为仅挂载 ontology-modeling 技能和建模 MCP，max_turns=80，高级设置“计划等待超时后”保持“继续等待用户确认”（关闭超时自动批准）；已有 agent_ontofoundry_qa 保留挂载 semantic-grounding、OntoFoundry 只读 MCP 与 OpenDataWorks 只读 MCP（odw_query_readonly，不要去掉）。
4. 从 agents/*.md 复制“系统提示词：”后的正文，同步并发布两个已有 Agent。不要把配置说明粘入系统正文。
5. 按 迁移说明.md 对建模 Agent 已有普通话题（is_agent_preview = 0）执行快照刷新 SQL，然后用一个旧会话与新会话冒烟验收。
STEPS
