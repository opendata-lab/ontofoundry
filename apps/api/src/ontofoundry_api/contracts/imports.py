"""Import workflow wire models; core definitions keep their existing schema."""

from uuid import UUID

from pydantic import Field, TypeAdapter

from ontofoundry_api.adapters.base import TranslationReport
from ontofoundry_api.contracts.session_writes import DraftIssueRead
from ontofoundry_api.domain.core import Strict


class ImportConfirm(Strict):
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_current_version_id: UUID | None
    idempotency_key: str = Field(min_length=8, max_length=64)


class ImportConfirmed(Strict):
    session_id: UUID
    report_id: UUID
    written_count: int = Field(default=0, ge=0)
    issues: list[DraftIssueRead] = Field(default_factory=list)


class ImportBlocked(Strict):
    target_id: UUID
    reason: str


class ImportProposalSummary(Strict):
    create: int
    update: int
    unchanged: int
    blocked: list[ImportBlocked]


class ImportSourceLocator(Strict):
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)


class ImportElementSource(Strict):
    material_id: UUID
    material_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    filename: str
    source_path: str
    locator: ImportSourceLocator
    quote: str


class ImportPreview(Strict):
    import_id: UUID
    adapter: str
    filename: str
    report: TranslationReport
    content_sha256: str
    raw_sha256: str
    formatted_sha256: str | None
    material_id: UUID | None
    base_version_id: UUID | None
    proposal_summary: ImportProposalSummary
    id_map: dict[str, str]
    element_sources: dict[str, ImportElementSource] = Field(default_factory=dict)
    document_error: bool
    confirmed: ImportConfirmed | None = None


def imports_schema():
    return TypeAdapter(ImportPreview | ImportConfirm | ImportConfirmed).json_schema()
