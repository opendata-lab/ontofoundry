"""Run-scoped proposal submission: checked and stored in one transaction."""

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProposalSubmitIssue(Strict):
    code: str
    message: str


class ProposalSubmitResponse(Strict):
    passed: bool
    errors: list[ProposalSubmitIssue]
    warnings: list[ProposalSubmitIssue] = Field(default_factory=list)
    reviewable_count: int = Field(ge=0)
    batch_id: str | None = None
    repair_used: int = Field(default=0, ge=0)
    repair_limit: int = Field(default=3, ge=0)


class NoChangeRequest(Strict):
    reason: str = Field(default="", max_length=500)


class NoChangeResponse(Strict):
    passed: bool
    errors: list[ProposalSubmitIssue] = Field(default_factory=list)
    detail: str = ""


def no_change_schema() -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "ontofoundry.no-change.v1.schema.json",
        **TypeAdapter(NoChangeRequest | NoChangeResponse).json_schema(),
    }
