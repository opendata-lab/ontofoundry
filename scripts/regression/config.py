"""Configuration loading for the OntoFoundry fixed regression suite."""

from __future__ import annotations

import datetime
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ALL_CASES: tuple[str, ...] = (
    "arch164",
    "pure_qa",
    "edit_single_description",
    "olap_no_pk",
    "doris_v2_v3_types",
    "beyond_truncation",
)

FORBIDDEN_PORT = 8900
DEFAULT_SYNTHETIC_CHECKLIST_PATH = Path(__file__).resolve().parent / "expected_synthetic_checklist.json"


@dataclass(frozen=True)
class QuestionReply:
    topic: str
    label: str
    reason: str


@dataclass(frozen=True)
class FreeTextReply:
    text: str
    reason: str


# Match a question topic and an explicit option label, independent of recommendation or order.
CASE_QUESTION_REPLIES: dict[str, tuple[QuestionReply, ...]] = {
    "arch164": (
        QuestionReply("本轮推进方式", "只补材料内的绑定缺口", "用户已要求建模，批准材料内有依据的补全。"),
        QuestionReply("补全", "补齐有依据的快照列和物理关联", "用户已要求补全材料范围内可核实的建模定义。"),
        QuestionReply("观测对象绑定", "先不执行", "材料未授权观测窗口或明细绑定口径，暂缓这项决定。"),
        QuestionReply("封闭代码表", "保持约束规则", "沿用材料已有的约束规则，值类型升级待用户决定。"),
    ),
    "pure_qa": (
        QuestionReply("修改", "仅回答诊断结论", "本用例只要求诊断，写入未获授权。"),
    ),
    "edit_single_description": (
        QuestionReply("说明", "仅修改指定对象的说明", "用户已指定对象、字段和说明原文。"),
    ),
    "olap_no_pk": (
        QuestionReply("建模", "按表结构建模，逻辑键待确认", "用户已要求建模，并明确逻辑键待确认。"),
        QuestionReply("逻辑键", "逻辑键待确认", "同步表没有 DDL 主键，业务逻辑键尚未获确认。"),
    ),
    "doris_v2_v3_types": (
        QuestionReply("类型", "按同步表结构建模", "用户已要求按同步表结构建模并核对列类型。"),
    ),
    "beyond_truncation": (
        QuestionReply("建模", "仅对目标表建模", "用户只授权对指定快照表建模。"),
    ),
}

# Natural-language fallback used when a question card supports free text (`other`)
# and none of the model's ad-hoc option labels match `CASE_QUESTION_REPLIES`.
CASE_FREE_TEXT_REPLIES: dict[str, FreeTextReply] = {
    "arch164": FreeTextReply(
        text="有表结构或材料依据的补全直接做（包括数据集快照日期列、已有关系的物理连接 data_join）；"
        "需要新增外键属性、将关系重化成新对象、补建观测或滚动事实映射、以及将约束规则升级为值类型的改动先不做，保持原样。",
        reason="选项未精确匹配，按用例预设文字答复：执行有依据的快照列与物理连接补全，暂缓新增元素与口径变更。",
    ),
    "pure_qa": FreeTextReply(
        text="只回答诊断结论，不要做任何修改、不要提交任何写入或改动草稿。",
        reason="选项未精确匹配，按用例预设文字答复：本用例只读诊断，不授权写入。",
    ),
    "edit_single_description": FreeTextReply(
        text="只修改指定对象类型的说明字段为要求原文，不要修改任何其他字段、属性、关系、数据集或映射。",
        reason="选项未精确匹配，按用例预设文字答复：仅更新指定对象的说明字段。",
    ),
    "olap_no_pk": FreeTextReply(
        text="按已同步表结构建立对象类型、属性、数据集和单表映射；该表没有 DDL 主键，逻辑键保持留空待确认，不要编造业务键。",
        reason="选项未精确匹配，按用例预设文字答复：按表结构建模，逻辑键留空待确认。",
    ),
    "doris_v2_v3_types": FreeTextReply(
        text="按已同步表结构建立对象类型、全部列属性、数据集和单表映射，如实映射各列物理类型，不做额外扩展。",
        reason="选项未精确匹配，按用例预设文字答复：按同步表结构完整建模。",
    ),
    "beyond_truncation": FreeTextReply(
        text="只针对提示中指定的目标快照表建立对象、全部列属性、数据集与单表映射并设置快照日期列，不对其他表建模。",
        reason="选项未精确匹配，按用例预设文字答复：仅对指定目标表建模并标注快照日期列。",
    ),
}


def parse_env_file(path: Path) -> dict[str, str]:
    """Read key=value pairs from a local .env file without modifying os.environ."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key.startswith("ONTOFOUNDRY_OAUTH_"):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        values[key] = val
    return values


def _split_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _port_of_url(url: str) -> int | None:
    parsed = urlsplit(url)
    return parsed.port


@dataclass
class RegressionConfig:
    """All runtime parameters for one regression run.

    Private dataset locations (external Doris schemas and material file path)
    are supplied via CLI flags or environment variables so the repository never
    stores intranet table names or private material paths.
    """

    mode: str = "auto"  # auto | legacy | simplified
    repo_path: Path = field(default_factory=lambda: Path(__file__).resolve().parents[2])
    git_ref: str | None = None
    api_url: str | None = None
    api_port: int = 18060
    public_api_host: str = "host.docker.internal"
    python_bin: Path | None = None
    env_file: Path | None = None

    dataagent_url: str = "http://127.0.0.1:8902"
    dataagent_website_id: str = "ontofoundry"
    dataagent_agent_id: str | None = None
    dataagent_access_key: str | None = None
    dataagent_container: str | None = "dataagent-backend-eval"
    modeling_mcp_token: str | None = None

    postgres_url: str | None = None
    postgres_image: str = "postgres:17-alpine"
    postgres_port: int = 15432

    doris_host: str = "127.0.0.1"
    doris_port: int = 9030
    doris_root_user: str = "root"
    doris_root_password: str = ""
    doris_sql_container: str | None = "dataagent-mysql"
    doris_sql_host: str = "host.docker.internal"
    doris_schemas: tuple[str, ...] = ()
    synthetic_schema: str | None = None
    synthetic_filler_count: int = 120

    material_path: Path | None = None
    arch164_checklist_path: Path | None = None
    permission_mode: str | None = None
    cases: tuple[str, ...] = ALL_CASES
    poll_interval_seconds: float = 2.0
    case_timeout_seconds: int = 1800

    run_id: str = field(
        default_factory=lambda: (
            datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
            + "-"
            + secrets.token_hex(3)
        )
    )
    output_dir: Path | None = None
    private_dir: Path | None = None
    keep_env: bool = False
    label: str = ""

    def resolve_paths_and_env(self) -> None:
        """Populate defaults from env vars and optional .env file, then validate."""
        if self.env_file is None:
            env_file_raw = os.environ.get("REGRESSION_ENV_FILE")
            if env_file_raw:
                self.env_file = Path(env_file_raw).expanduser()
        file_env = parse_env_file(self.env_file) if self.env_file else {}

        def pick(current: str | None, *keys: str) -> str | None:
            if current:
                return current
            for k in keys:
                val = os.environ.get(k) or file_env.get(k)
                if val:
                    return val
            return None

        self.dataagent_website_id = (
            pick(None, "REGRESSION_DATAAGENT_WEBSITE_ID", "ONTOFOUNDRY_DATAAGENT_WEBSITE_ID")
            or self.dataagent_website_id
        )
        self.dataagent_agent_id = pick(
            self.dataagent_agent_id,
            "REGRESSION_DATAAGENT_AGENT_ID",
            "ONTOFOUNDRY_DATAAGENT_AGENT_ID",
        )
        self.dataagent_access_key = pick(
            self.dataagent_access_key,
            "REGRESSION_DATAAGENT_ACCESS_KEY",
            "ONTOFOUNDRY_DATAAGENT_ACCESS_KEY",
        )
        self.modeling_mcp_token = pick(
            self.modeling_mcp_token,
            "REGRESSION_MODELING_MCP_TOKEN",
            "ONTOFOUNDRY_MODELING_MCP_TOKEN",
        )

        if not self.doris_schemas:
            self.doris_schemas = _split_csv(os.environ.get("REGRESSION_DORIS_SCHEMAS"))
        if self.synthetic_schema is None:
            env_synth = os.environ.get("REGRESSION_SYNTHETIC_SCHEMA")
            self.synthetic_schema = env_synth.strip() if env_synth and env_synth.strip() else f"of_reg_synth_{secrets.token_hex(4)}"
        if self.material_path is None:
            mat_raw = os.environ.get("REGRESSION_MATERIAL_PATH")
            if mat_raw:
                self.material_path = Path(mat_raw).expanduser()
        if self.arch164_checklist_path is None:
            chk_raw = (
                os.environ.get("REGRESSION_ARCH164_CHECKLIST_PATH")
                or os.environ.get("REGRESSION_EXPECTED_CHECKLIST_PATH")
            )
            if chk_raw:
                self.arch164_checklist_path = Path(chk_raw).expanduser()

        if self.python_bin is None:
            venv_py = self.repo_path / "apps" / "api" / ".venv" / "bin" / "python"
            self.python_bin = venv_py if venv_py.exists() else Path(os.environ.get("PYTHON", "python3"))

        base_state = Path(
            os.environ.get(
                "REGRESSION_STATE_DIR",
                str(Path.home() / ".local" / "share" / "ontofoundry-regression"),
            )
        ).expanduser()
        if self.private_dir is None:
            self.private_dir = base_state / self.run_id / "raw"
        if self.output_dir is None:
            self.output_dir = base_state / self.run_id / "report"

        self.validate()

    def validate(self) -> None:
        if self.mode not in {"auto", "legacy", "simplified"}:
            raise ValueError(f"Unsupported mode: {self.mode}")
        if self.api_port == FORBIDDEN_PORT:
            raise ValueError(f"Refusing to run OntoFoundry API on forbidden port {FORBIDDEN_PORT}")
        if self.api_url and _port_of_url(self.api_url) == FORBIDDEN_PORT:
            raise ValueError(f"Refusing to target forbidden port {FORBIDDEN_PORT} in api_url")
        if _port_of_url(self.dataagent_url) == FORBIDDEN_PORT:
            raise ValueError(
                f"Refusing to target forbidden DataAgent port {FORBIDDEN_PORT}; "
                "use an isolated eval port such as 8902"
            )
        unknown = [c for c in self.cases if c not in ALL_CASES]
        if unknown:
            raise ValueError(f"Unknown regression case(s): {unknown}; valid: {ALL_CASES}")
        if self.synthetic_schema is not None and self.synthetic_schema in self.doris_schemas:
            raise ValueError(
                f"synthetic_schema ({self.synthetic_schema!r}) must not overlap with doris_schemas"
            )
        if self.material_path is not None and not self.material_path.is_file():
            raise FileNotFoundError(f"Material file not found: {self.material_path}")
        if self.arch164_checklist_path is not None and not self.arch164_checklist_path.is_file():
            raise FileNotFoundError(f"arch164 checklist file not found: {self.arch164_checklist_path}")
