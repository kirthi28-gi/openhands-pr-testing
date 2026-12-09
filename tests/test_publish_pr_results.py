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


def _historical_comment(entries):
    """Build a PR comment whose regression section carries ``entries``."""
    return build_comment(
        {
            "environment_ready": True,
            "test_suite_executed": True,
            "harness_final_exit_code": 0,
            "regression_test_results": entries,
        },
        {},
        "",
        "",
    )


def test_execution_error_entry_counted_as_failed_not_skipped():
    """A timeout/execution-error entry must read as failed, not skipped."""
    body = _historical_comment(
        [
            {
                "test_file": "tests/generated/test_old_timeout.py",
                "error": "Timeout > 120 seconds",
                "passed": False,
                "status": "error",
            }
        ]
    )

    assert (
        "- **0/1** historical tests passed, 1 failed, 0 skipped" in body
    )
    assert "1 skipped" not in body


def test_synthetic_skipped_entry_remains_skipped():
    """The no-approved-tests entry stays SKIPPED in the comment."""
    body = _historical_comment(
        [
            {
                "test_file": "(approved regression tests)",
                "error": "Approved regression tests not executed (SKIPPED)",
                "passed": False,
                "status": "skipped",
            }
        ]
    )

    assert (
        "- **0/1** historical tests passed, 0 failed, 1 skipped" in body
    )
    assert "1 failed" not in body


def test_status_field_drives_all_historical_counts():
    """passed/failed/error/skipped statuses map to the comment buckets."""
    body = _historical_comment(
        [
            {"test_file": "ok.py", "passed": True, "status": "passed"},
            {
                "test_file": "bad.py",
                "exit_code": 1,
                "passed": False,
                "status": "failed",
            },
            {
                "test_file": "timeout.py",
                "error": "Timeout > 120 seconds",
                "passed": False,
                "status": "error",
            },
            {
                "test_file": "(approved regression tests)",
                "error": "Approved regression tests not executed (SKIPPED)",
                "passed": False,
                "status": "skipped",
            },
        ]
    )

    assert (
        "- **1/4** historical tests passed, 2 failed, 1 skipped" in body
    )


def test_legacy_entries_without_status_keep_legacy_counts():
    """Older reports (no status field) render exactly as before."""
    body = _historical_comment(
        [
            {"test_file": "ok.py", "passed": True},
            {"test_file": "bad.py", "passed": False},
            {"test_file": "legacy_error.py", "passed": False, "error": "boom"},
        ]
    )

    assert (
        "- **1/3** historical tests passed, 1 failed, 1 skipped" in body
    )
