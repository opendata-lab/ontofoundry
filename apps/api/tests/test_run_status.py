import pytest

from ontofoundry_api.services.dataagent import to_run_status


@pytest.mark.parametrize(
    ("task_status", "expected"),
    [
        ("waiting", "queued"),
        ("running", "running"),
        ("waiting_input", "waiting_input"),
        ("waiting_permission", "waiting_permission"),
        ("finished", "finished"),
        ("error", "failed"),
        ("suspended", "cancelled"),
        ("unknown", "failed"),
        (None, "failed"),
    ],
)
def test_to_run_status(task_status, expected):
    assert to_run_status(task_status) == expected
