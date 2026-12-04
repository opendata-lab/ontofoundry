"""Dataset source validation requests."""

from ontofoundry_api.domain.core import Dataset, Strict


class DatasetCheck(Strict):
    dataset: Dataset
    expected_session_revision: int | None = None
    session_id: str | None = None
