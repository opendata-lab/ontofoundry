"""Session-scoped modeling MCP endpoint (POST /api/v1/mcp/modeling)."""

import json

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ontofoundry_api.api.auth import principal_for_user, require_modeling_mcp_token
from ontofoundry_api.api.mcp_rpc import (
    MODELING_MAX_REQUEST_BYTES,
    ToolSpec,
    execute_tool,
    handle_rpc,
)
from ontofoundry_api.database import get_db
from ontofoundry_api.services.mcp_modeling import INPUTS, MODELING_SCOPES, invoke

router = APIRouter(prefix="/api/v1/mcp/modeling", tags=["mcp-modeling"])

INSTRUCTIONS = (
    "会话级建模 MCP 接口（6 读 2 写）。每次调用都必须传入当前会话的 session_id；"
    "所有读取都基于本会话当前草稿（含未发布修改与暂存实例）和本空间已同步表与材料库。"
    "读工具单页控制在 12 KB 内，超出时返回 next_cursor 分页，不截断；单个元素超限时整份返回。"
    "写工具（apply_changes、add_objects_from_tables）直接原子写入本会话草稿（实例一律暂存至发布），"
    "操作者记为会话创建人（actor_kind=agent）；结构错误整次拒绝并返回 isError=false 及字段级 errors，"
    "完整性问题不拒绝、随结果 issues 返回；用户口述事实可附 kind='manual' 人工担保证据，作者与时间由平台填写。"
)

PATCH_EXAMPLE = {
    "session_id": "当前会话ID",
    "ops": [
        {
            "operation": "patch",
            "target_kind": "object_type",
            "target_id": "a47b34bb-4811-4786-a12a-17e881d95e8d",
            "fields": {"description": "记录虚构门店的营业信息"},
        }
    ],
}

LINK_DATA_JOIN_PATCH_EXAMPLE = {
    "session_id": "当前会话ID",
    "ops": [
        {
            "operation": "patch",
            "target_kind": "link_type",
            "target_id": "44444444-4444-4444-8444-444444444444",
            "fields": {
                "data_join": {
                    "dataset_id": "11111111-1111-4111-8111-111111111111",
                    "source_columns": ["order_id"],
                    "target_columns": ["customer_code"],
                }
            },
        }
    ],
}

METRIC_CREATE_EXAMPLES = {
    "simple": {
        "session_id": "当前会话ID",
        "ops": [{
            "operation": "create", "target_kind": "metric",
            "fields": {
                "name": "fiction_order_amount_sum", "display_name": "虚构订单总额",
                "kind": "simple", "dataset_id": "11111111-1111-4111-8111-111111111111",
                "aggregation": "sum",
                "measure": {"column": "order_amount"},
            },
        }],
    },
    "ratio": {
        "session_id": "当前会话ID",
        "ops": [{
            "operation": "create", "target_kind": "metric",
            "fields": {
                "name": "fiction_order_paid_rate", "display_name": "虚构订单支付率",
                "kind": "ratio",
                "numerator_id": "22222222-2222-4222-8222-222222222222",
                "denominator_id": "33333333-3333-4333-8333-333333333333",
            },
        }],
    },
    "expression": {
        "session_id": "当前会话ID",
        "ops": [{
            "operation": "create", "target_kind": "metric",
            "fields": {
                "name": "fiction_high_value_orders", "display_name": "虚构高价值订单数",
                "kind": "expression", "dataset_id": "11111111-1111-4111-8111-111111111111",
                "expression": "COUNT_DISTINCT(CASE WHEN order_amount >= 100 THEN order_id END)",
            },
        }],
    },
}

MATERIAL_EVIDENCE_EXAMPLE = {
    "kind": "material", "material_id": "材料ID",
    "locator": {"line_start": 1, "line_end": 3}, "quote": "材料原文摘录",
}

TOOLS = {
    "list_changes": ToolSpec(
        "查看未发布修改",
        "默认 view=changes，列出当前草稿相对发布基线的未发布差异（含暂存实例、前后值、"
        "字段差异、最近修改人及撤销依赖），可按 element_id、actor_kind 或 actor_id 筛选。"
        "view=review 返回本会话的 review_items（待核对项），按页码 page（从 1 起，每页最多 10 条）分页，返回 page、total_pages、total、remaining，"
        "第 1 页附 counts_by_kind（各类计数）；支持 review_kind（link_join_candidate / dataset_connection_candidate / snapshot_date_candidate / physical_relationship / relationship_binding）"
        "及 element_id 筛选，变更筛选后可直接从 page=1 翻页，无需游标。"
        "link_join_candidate 的每个候选、dataset_connection_candidate（单一可用连接直接附在顶层 apply_op，多个列在 candidates）与 snapshot_date_candidate 的每个候选列均附 apply_op，确认依据后可直接原样放入 apply_changes.ops[] 提交；"
        "补全后自动消失，写入时重校验。view=changes 仍用 next_cursor 分页续读",
        read_only=True,
        destructive=False,
    ),
    "list_tables": ToolSpec(
        "检索数据表",
        "在本空间全部已同步表中搜索紧凑表清单，支持按表名、表注释、列名、列注释关键词或 names[] 列表筛选；命中表与未命中 names（missing_names / missing_names_total）均统一通过 next_cursor 分页续读",
        read_only=True,
        destructive=False,
    ),
    "describe_tables": ToolSpec(
        "查看表结构",
        "读取指定已同步表的列定义、物理类型、推导 value_kind、主键、外键与注释，支持按列关键词过滤；已匹配表与未匹配选择器（missing / missing_total）均统一通过 next_cursor 分页续读",
        read_only=True,
        destructive=False,
    ),
    "read_material": ToolSpec(
        "读取材料",
        "读取本空间材料及对话附件；对话中给出的附件 ID（material_id）是材料库 ID、不是本地文件路径，必须用本工具按 material_id 读取，不要当作文件路径读。"
        "不带 material_id 时按名称搜索本空间材料列表；带 material_id 时按真实 1 起始行号流式分页读取（单行上限 64 KB）；5 MB 以内支持 outline 大纲与 json_pointer 精确读取。material.total_lines 仅在 outline / json_pointer 模式，或按行读取到达文件末尾（未因 end_line 或 12 KB 分页提前停止）时返回",
        read_only=True,
        destructive=False,
    ),
    "search_elements": ToolSpec(
        "搜索草稿元素",
        "在本会话当前草稿与暂存实例中检索全部类型元素（含映射与实例），支持 kinds 过滤、关系扩展与分页",
        read_only=True,
        destructive=False,
    ),
    "get_element": ToolSpec(
        "读取草稿元素",
        "按 UUID 返回本会话当前草稿或暂存实例的完整定义与 referenced_by 反查列表（反查超限时返回 referenced_by_total 与 next_cursor，传入 cursor 续读），可通过 include_evidence 按需带证据",
        read_only=True,
        destructive=False,
    ),
    "apply_changes": ToolSpec(
        "写入草稿变更",
        "一次原子提交 ops 列表，覆盖全部定义与暂存文档实例。每项必填 operation 和 target_kind；"
        "create 必填 fields，可省略 target_id；patch 必填 target_id（UUID）和 fields，只改传入字段；"
        "delete 必填 target_id，不传 fields。仅改一个对象的说明示例（使用自己的会话和对象 ID）："
        + json.dumps(PATCH_EXAMPLE, ensure_ascii=False)
        + "。给关系配物理连接（data_join）只要求填判断部分：映射数据集（多对一/一对一直接复用源表数据集，无需新增外键属性）"
        "只需 dataset_id、source_columns、target_columns；direct 只需 source_property_ids、target_property_ids；"
        "kind、source_key、target_key 可省略由平台按同批最终草稿自动推断（歧义或失败时报错并列出可用键）。最小示例："
        + json.dumps(LINK_DATA_JOIN_PATCH_EXAMPLE, ensure_ascii=False)
        + "。新建指标必须声明 kind（simple / ratio / expression）；measure、time_field、filters[].column 为列引用对象"
        ' {"column": "列名"}（与所属指标同数据集时可省略 dataset_id）；filters[].operator 合法值为 '
        "eq/ne/gt/ge/lt/le/in/not_in/between/is_null/not_null；aggregation='count' 统计行数不填 measure（去重用 count_distinct，排空用 expression）。最小示例："
        + "simple："
        + json.dumps(METRIC_CREATE_EXAMPLES["simple"], ensure_ascii=False)
        + "；ratio（仅填 numerator_id 与 denominator_id，不填 dataset_id）："
        + json.dumps(METRIC_CREATE_EXAMPLES["ratio"], ensure_ascii=False)
        + "；expression："
        + json.dumps(METRIC_CREATE_EXAMPLES["expression"], ensure_ascii=False)
        + "。同一调用内可用 {client_ref} 引用本批新建元素，跨调用使用返回的 target_id。"
        "材料证据最小示例（quote 与 locator 同级，不在 locator 内）："
        + json.dumps(MATERIAL_EVIDENCE_EXAMPLE, ensure_ascii=False)
        + "。对话口述事实可附 {kind: 'manual', note: '...'} 人工担保证据，作者与时间由平台写入。"
        "结构错误整次拒绝（isError=false，errors[] 含 path、code、message、fix 与可选 candidates）；完整性问题随 issues 返回",
        read_only=False,
        destructive=False,
    ),
    "add_objects_from_tables": ToolSpec(
        "批量从数据表展开对象",
        "传入 session_id 和 objects；objects 每项至少填写 table（已同步表选择器）和 name（对象英文标识）。"
        "一次原子展开多张表的对象类型、属性、表数据集与单表映射，返回对象和列属性 UUID。"
        "可选 value_types 与 objects 同级，每项填写 name、columns（裸列名在本批展开属性中唯一命中时自动补限定，歧义时改用 '对象名.列名'）；"
        'values 传标量数组（如 ["active", "paused", "closed"]，不要传对象数组），省略时从首列注释解析枚举。'
        "业务键（key_columns）缺省取表 DDL 主键（剔除 snapshot_date_column）；"
        "无 DDL 主键时可显式传入业务键，或留空以完整性问题返回。"
        "objects 每项可指定 snapshot_date_column、exclude_columns、boolean_columns、properties 单列覆盖与 material/manual 证据",
        read_only=False,
        destructive=False,
    ),
}


@router.post("")
async def rpc(
    request: Request,
    db: Session = Depends(get_db),
    _: None = Depends(require_modeling_mcp_token),
):
    def build_principal(user, workspace_id: str):
        return principal_for_user(
            user,
            request,
            service_token_id="modeling",
            service_workspace_id=workspace_id,
            scopes=MODELING_SCOPES,
        )

    return await handle_rpc(
        request,
        tools=TOOLS,
        inputs=INPUTS,
        instructions=INSTRUCTIONS,
        max_request_bytes=MODELING_MAX_REQUEST_BYTES,
        call_tool=lambda name, args, _rid: execute_tool(
            lambda: invoke(
                db,
                name,
                args,
                request.app.state.settings,
                build_principal=build_principal,
            ),
            all_details=True,
            business_errors_as_result=True,
        ),
    )


@router.get("", status_code=405)
def no_sse():
    return {"detail": "此服务使用 MCP 2026-07-28 请求级 HTTP JSON，不提供独立 SSE 流"}
