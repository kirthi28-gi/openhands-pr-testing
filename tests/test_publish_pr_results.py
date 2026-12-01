import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / ".github/scripts")
)

from publish_pr_results import build_comment, determine_test_status


def test_passed_requires_actual_execution():
    assert determine_test_status(
        {
            "environment_ready": True,
            "test_suite_executed": True,
            "harness_final_exit_code": 0,
        },
        {},
    ) == "PASSED"


def test_failed_execution():
    assert determine_test_status(
        {
            "environment_ready": True,
            "test_suite_executed": True,
            "harness_final_exit_code": 1,
        },
        {},
    ) == "FAILED"


def test_environment_failure_is_not_test_failure():
    assert determine_test_status(
        {
            "environment_ready": False,
            "test_suite_executed": False,
            "harness_final_exit_code": 1,
        },
        {"final_exit_code": 1},
    ) == "NOT EXECUTED"


def test_missing_execution_evidence_is_not_passed():
    assert determine_test_status({}, {"final_exit_code": 0}) == "NOT EXECUTED"


def test_comment_contains_test_cases_and_artifact():
    body = build_comment(
        {
            "environment_ready": True,
            "test_suite_executed": True,
            "harness_final_exit_code": 0,
            "modified_files": ["src/example.py"],
        },
        {},
        "TC-001: Example test",
        "https://github.com/example/repo/actions/runs/123/artifacts/456",
    )
    assert "PASSED" in body
    assert "TC-001" in body
    assert "src/example.py" in body
    assert "Download generated tests" in body


def test_comment_redacts_secrets_and_neutralizes_mentions():
    body = build_comment(
        {
            "environment_ready": True,
            "test_suite_executed": True,
            "harness_final_exit_code": 0,
        },
        {},
        "password=supersecret @everyone",
        "",
    )
    assert "supersecret" not in body
    assert "@\u200beveryone" in body


def test_comment_includes_failure_evidence_and_environment_blockers():
    body = build_comment(
        {
            "environment_ready": True,
            "test_suite_executed": True,
            "harness_final_exit_code": 1,
            "blockers": ["A required service was unavailable"],
            "failures": [
                {
                    "category": "assertion_failure",
                    "failing_test": "test_checkout_total",
                    "evidence": "Expected 100 but received 90",
                    "root_cause": "Incorrect total calculation",
                    "root_cause_evidence": "Captured assertion output",
                    "repair_action": "Correct the total calculation",
                }
            ],
        },
        {},
        "TC-001: Checkout total",
        "",
    )

    assert "FAILED" in body
    assert "test\\_checkout\\_total" in body
    assert "Expected 100 but received 90" in body
    assert "Incorrect total calculation" in body
    assert "Captured assertion output" in body
    assert "Correct the total calculation" in body
    assert "A required service was unavailable" in body


def test_integrity_block_is_not_executed():
    assert determine_test_status(
        {
            "environment_ready": True,
            "test_execution_attempted": False,
            "test_suite_executed": False,
        },
        {},
    ) == "NOT EXECUTED"


def test_attempted_command_without_result_is_unknown():
    assert determine_test_status(
        {
            "environment_ready": True,
            "test_execution_attempted": True,
            "test_suite_executed": False,
        },
        {},
    ) == "UNKNOWN"


def test_boolean_exit_code_is_not_a_valid_test_result():
    assert determine_test_status(
        {
            "environment_ready": True,
            "test_execution_attempted": True,
            "test_suite_executed": True,
            "harness_final_exit_code": True,
        },
        {},
    ) == "UNKNOWN"


def test_only_workflow_bot_comment_is_owned():
    from publish_pr_results import find_owned_comment, MARKER

    comments = [
        {
            "id": 1,
            "body": MARKER + "\nUser comment",
            "user": {"login": "some-user"},
        },
        {
            "id": 2,
            "body": MARKER + "\nWorkflow comment",
            "user": {"login": "github-actions[bot]"},
        },
    ]

    assert find_owned_comment(comments)["id"] == 2


def test_user_comment_is_not_treated_as_workflow_comment():
    from publish_pr_results import find_owned_comment, MARKER

    comments = [{
        "id": 1,
        "body": MARKER + "\nUser comment",
        "user": {"login": "some-user"},
    }]

    assert find_owned_comment(comments) is None
