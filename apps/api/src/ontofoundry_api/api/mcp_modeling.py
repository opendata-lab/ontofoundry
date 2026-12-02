"""Session-scoped modeling MCP endpoint (POST /api/v1/mcp/modeling)."""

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
    "会话级建模 MCP 接口。每次调用都必须传入当前会话的 session_id；"
    "所有读取都基于本会话当前草稿（含未发布修改与暂存实例）和本空间已同步表与材料库。"
    "读工具单页控制在 12 KB 内，超出时返回 next_cursor 分页，不截断；单个元素超限时整份返回。"
)

TOOLS = {
    "list_changes": ToolSpec(
        "查看未发布修改",
        "列出本会话未发布修改（前后值、字段差异、修改人、依赖），可按 element_id、actor_kind 或 actor_id 筛选并分页",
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
