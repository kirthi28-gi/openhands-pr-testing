"""Focused tests for terminal error reporting in generate_tests.py."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import generate_tests as gt  # noqa: E402


API_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "generate_tests.py", line 653, in _main\n'
    "    conversation.run()\n"
    "litellm.APIError: HTTP 500 from OpenAI-compatible API\n"
)

MISSING_COMMAND_FAILURE = (
    "Independent environment verification could not complete: RuntimeError: "
    "Command failed with exit code 1: test -f /workspace/openhands-test-command "
    "&& test ! -L /workspace/openhands-test-command"
)


def _error(**overrides):
    options = {
        "environment_ready": False,
        "test_suite_executed": False,
        "test_result": SimpleNamespace(
            exit_code=1,
            stdout=MISSING_COMMAND_FAILURE,
            stderr="Independent environment verification failed; test suite was not run.",
        ),
        "conversation_error": API_TRACEBACK,
        "environment_verification": {"failures": [MISSING_COMMAND_FAILURE]},
        "report_valid": False,
    }
    options.update(overrides)
    return gt.final_failure_error(**options)


def test_agent_api_exception_is_preserved_in_final_error():
    error = _error()

    assert error is not None
    message = str(error)
    assert "HTTP 500" in message
    assert "conversation.run()" in message
    assert API_TRACEBACK.strip() in message


def test_missing_test_command_failure_is_reported():
    error = _error()

    assert error is not None
    assert "openhands-test-command" in str(error)
    assert MISSING_COMMAND_FAILURE in str(error)


def test_verification_failure_does_not_report_a_test_suite_failure():
    error = _error()

    assert error is not None
    message = str(error)
    assert message.startswith(
        "Test generation could not proceed because independent environment "
        "verification failed."
    )
    assert "Test suite executed: no" in message
    assert "Repository test command reported failures" not in message


def test_fallback_report_is_written_when_agent_report_is_missing(tmp_path):
    path = gt.write_fallback_report(tmp_path, "agent report download failed")
    report = json.loads(path.read_text(encoding="utf-8"))

    assert path.name == "openhands-report.json"
    assert report["result"] == "failed"
    assert "Environment preparation failed or agent report was unavailable." in report["limitations"]
    assert "agent report download failed" in report["limitations"]
    assert report["modified_files"] == []
    assert report["proposed_patches"] == []
    assert report["verified_test_results"] == []


def test_existing_suite_failure_message_is_preserved():
    error = _error(
        environment_ready=True,
        test_suite_executed=True,
        test_result=SimpleNamespace(exit_code=1, stdout="FAILED tests/test_x.py", stderr=""),
        conversation_error=None,
        environment_verification={"failures": []},
        report_valid=True,
    )

    assert error is not None
    assert "Repository test command reported failures" in str(error)


def test_successful_execution_has_no_final_error():
    assert _error(
        environment_ready=True,
        test_suite_executed=True,
        test_result=SimpleNamespace(exit_code=0, stdout="passed", stderr=""),
        conversation_error=None,
        environment_verification={"failures": []},
        report_valid=True,
    ) is None


# ---------------------------------------------------------------------------
# Historical approved regression tests vs. the final job status
# ---------------------------------------------------------------------------


def _clean(**overrides):
    """Options where the generated test suite itself passed."""
    options = {
        "environment_ready": True,
        "test_suite_executed": True,
        "test_result": SimpleNamespace(exit_code=0, stdout="passed", stderr=""),
        "conversation_error": None,
        "environment_verification": {"failures": []},
        "report_valid": True,
    }
    options.update(overrides)
    return options


def _passed_history():
    return [
        {
            "test_file": "tests/generated/test_old_ok.py",
            "exit_code": 0,
            "passed": True,
            "status": "passed",
        }
    ]


def _failed_history():
    return [
        {
            "test_file": "tests/generated/test_old_broken.py",
            "exit_code": 1,
            "passed": False,
            "status": "failed",
        }
    ]


def _skipped_history():
    """Shape produced when no approved historical tests are available."""
    return [
        {
            "test_file": "(approved regression tests)",
            "error": "Approved regression tests not executed (SKIPPED)",
            "passed": False,
            "status": "skipped",
        }
    ]


def _error_history():
    """Shape produced when a historical test could not be executed."""
    return [
        {
            "test_file": "tests/generated/test_old_timeout.py",
            "error": "Timeout > 120 seconds",
            "passed": False,
            "status": "error",
        }
    ]


def test_all_historical_tests_pass_produces_no_failure():
    assert gt.historical_failure_error(_passed_history()) is None
    assert (
        gt.final_failure_error(
            **_clean(), regression_test_results=_passed_history()
        )
        is None
    )


def test_one_historical_failure_fails_final_status():
    error = gt.final_failure_error(
        **_clean(), regression_test_results=_failed_history()
    )

    # A non-None terminal error is raised by _main(), which makes the
    # test-generation job exit non-zero (GitHub check fails).
    assert error is not None
    assert isinstance(error, RuntimeError)
    message = str(error)
    assert "Historical regression tests failed" in message
    assert "tests/generated/test_old_broken.py" in message
    # A clean generated run is not blamed for the historical failure.
    assert "Repository test command reported failures" not in message


def test_no_historical_tests_available_is_skipped_not_failed():
    # No regression data at all.
    assert gt.historical_failure_error(None) is None
    assert gt.historical_failure_error([]) is None
    assert gt.final_failure_error(**_clean()) is None
    assert (
        gt.final_failure_error(**_clean(), regression_test_results=[])
        is None
    )
    # Explicit SKIPPED entry: reported, but never a job failure.
    assert gt.historical_failure_error(_skipped_history()) is None
    assert (
        gt.final_failure_error(
            **_clean(), regression_test_results=_skipped_history()
        )
        is None
    )


def test_historical_execution_error_is_reported_as_failure():
    error = gt.final_failure_error(
        **_clean(), regression_test_results=_error_history()
    )

    assert error is not None
    message = str(error)
    assert "could not be executed" in message
    assert "tests/generated/test_old_timeout.py" in message
    assert "Timeout > 120 seconds" in message


def test_generated_failure_reporting_is_preserved_with_history():
    """Existing generated-test failure text still appears (and still fails)."""
    error = gt.final_failure_error(
        **_clean(
            test_result=SimpleNamespace(
                exit_code=1, stdout="FAILED tests/test_x.py", stderr=""
            )
        ),
        regression_test_results=_failed_history(),
    )

    assert error is not None
    message = str(error)
    assert "Repository test command reported failures" in message
    assert "Historical regression tests failed" in message


def test_generated_failure_without_history_is_unchanged():
    error = gt.final_failure_error(
        **_clean(
            test_result=SimpleNamespace(
                exit_code=1, stdout="FAILED tests/test_x.py", stderr=""
            )
        )
    )

    assert error is not None
    assert str(error) == (
        "Repository test command reported failures. "
        "See the GitHub Actions logs for details."
    )


def test_untagged_non_passing_history_fails_safe():
    """Entries lacking a status field must not silently pass the run."""
    assert gt.historical_failure_error(
        [{"test_file": "tests/generated/test_old.py", "passed": False}]
    ) is not None
    assert gt.historical_failure_error(
        [{"test_file": "tests/generated/test_old.py", "error": "boom"}]
    ) is not None


def test_final_status_wiring_passes_historical_results():
    """_main() must hand its regression results to final_failure_error()."""
    source = (
        Path(__file__).resolve().parents[1]
        / ".github"
        / "scripts"
        / "generate_tests.py"
    ).read_text(encoding="utf-8")

    assert "regression_test_results=regression_test_results" in source
    assert "def historical_failure_error" in source


# ---------------------------------------------------------------------------
# Manifest validation: corrupt/missing sources are ERROR, absent tests SKIPPED
# ---------------------------------------------------------------------------


def test_no_approved_tests_reports_skipped_and_job_is_unaffected():
    """No approved tests (or an explicit SKIPPED status) never fails the run."""
    for status in ("SKIPPED", "OK", ""):
        entries = gt.finalize_regression_results(
            [], load_error=None, regression_status=status
        )
        assert [e["status"] for e in entries] == ["skipped"]
        assert gt.historical_failure_error(entries) is None
        assert (
            gt.final_failure_error(
                **_clean(), regression_test_results=entries
            )
            is None
        )


def test_corrupt_manifest_is_error_and_fails_the_job(tmp_path):
    """A manifest that cannot be parsed is an execution error, not SKIPPED."""
    manifest = tmp_path / "MANIFEST.json"
    manifest.write_text("{ this is not json", encoding="utf-8")

    tests_dir, load_error = gt.validate_regression_source(str(manifest))
    assert tests_dir is None
    assert load_error is not None
    assert "MANIFEST.json" in load_error

    entries = gt.finalize_regression_results(
        [], load_error=load_error, regression_status="OK"
    )
    assert [e["status"] for e in entries] == ["error"]
    error = gt.final_failure_error(
        **_clean(), regression_test_results=entries
    )
    assert error is not None
    assert "MANIFEST.json" in str(error)


def test_missing_approved_directory_is_error_and_fails_the_job(tmp_path):
    """Regression data expected but the approved directory is missing."""
    manifest = tmp_path / "missing-dir" / "MANIFEST.json"

    tests_dir, load_error = gt.validate_regression_source(str(manifest))
    assert tests_dir is None
    assert load_error is not None
    assert "directory" in load_error.lower()

    entries = gt.finalize_regression_results(
        [], load_error=load_error, regression_status="OK"
    )
    assert [e["status"] for e in entries] == ["error"]
    assert (
        gt.final_failure_error(
            **_clean(), regression_test_results=entries
        )
        is not None
    )


def test_missing_manifest_file_in_existing_directory_is_error(tmp_path):
    tests_dir, load_error = gt.validate_regression_source(
        str(tmp_path / "MANIFEST.json")
    )
    assert tests_dir is None
    assert load_error is not None
    assert "not found" in load_error


def test_valid_manifest_resolves_approved_directory(tmp_path):
    manifest = tmp_path / "MANIFEST.json"
    manifest.write_text('{"tests": []}', encoding="utf-8")

    tests_dir, load_error = gt.validate_regression_source(str(manifest))
    assert load_error is None
    assert tests_dir == tmp_path


def test_error_status_without_results_fails_the_job():
    """REGRESSION_STATUS=ERROR must not degrade to a passing SKIPPED."""
    entries = gt.finalize_regression_results(
        [], load_error=None, regression_status="ERROR"
    )
    assert [e["status"] for e in entries] == ["error"]
    assert (
        gt.final_failure_error(
            **_clean(), regression_test_results=entries
        )
        is not None
    )


def test_execution_error_is_recorded_alongside_partial_results():
    """A crash mid-run keeps partial results and still fails the job."""
    partial = [
        {
            "test_file": "tests/generated/test_ok.py",
            "exit_code": 0,
            "passed": True,
            "status": "passed",
        }
    ]
    entries = gt.finalize_regression_results(
        partial,
        load_error="Could not execute approved regression tests: boom",
        regression_status="OK",
    )

    assert [e["status"] for e in entries] == ["passed", "error"]
    assert (
        gt.final_failure_error(
            **_clean(), regression_test_results=entries
        )
        is not None
    )


# ---------------------------------------------------------------------------
# Step summary must never claim PASSED when historical tests failed
# ---------------------------------------------------------------------------


def test_step_summary_never_says_passed_when_history_fails():
    assert gt.final_result_label(0, _passed_history()) == "PASSED"
    assert gt.final_result_label(0, _skipped_history()) == "PASSED"
    assert gt.final_result_label(0, None) == "PASSED"

    for history in (_failed_history(), _error_history()):
        label = gt.final_result_label(0, history)
        assert "PASSED" not in label
        assert label.startswith("FAILED")
        assert "historical regression tests failed" in label

    # Generated failures keep the plain FAILED label.
    assert gt.final_result_label(1, _passed_history()) == "FAILED"


def test_summary_and_manifest_wiring_is_present_in_source():
    source = (
        Path(__file__).resolve().parents[1]
        / ".github"
        / "scripts"
        / "generate_tests.py"
    ).read_text(encoding="utf-8")

    assert "final_result_label(" in source
    assert "validate_regression_source(" in source
    assert "finalize_regression_results(" in source
    # The silent SKIPPED-only injection is gone.
    assert "silently omitting historical tests" not in source
