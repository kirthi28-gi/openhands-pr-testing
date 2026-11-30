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
