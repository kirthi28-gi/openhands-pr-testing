
"""Tests for the trusted sandbox network setup and package proxy."""

import subprocess
import tempfile
import io
import os
import shlex
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import generate_tests as gt  # noqa: E402
import package_proxy as proxy  # noqa: E402
import pr_test_harness as harness  # noqa: E402
import sandbox_network as sn  # noqa: E402


def _record(monkeypatch, target, attribute="run"):
    calls = []

    def recorder(*args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(target, attribute, recorder)
    return calls


def _run_sudoers_cleanup(directory):
    """Run the sudoers-file matching and removal logic in a temporary directory."""
    script = r"""
set +e
sudoers_found=$(find "$TEST_TMPDIR" -type f \
  -exec grep -l -- 'openhands' {} + 2>/dev/null)
sudoers_rc=$?
set -e

if [ "$sudoers_rc" -gt 1 ]; then
  echo GENUINE_ERROR
  exit 1
fi

if [ -n "$sudoers_found" ]; then
  printf '%s\n' "$sudoers_found" | xargs -r rm -f
  echo REMOVE
else
  echo NO_MATCH_OK
fi
"""

    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "TEST_TMPDIR": str(directory)},
    )


def test_sudoers_pipefail_no_match(tmp_path):
    """A missing match should be treated as success, not as a shell error."""
    result = _run_sudoers_cleanup(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "NO_MATCH_OK" in result.stdout


def test_sudoers_pipefail_with_match(tmp_path):
    """A matching sudoers file should be removed."""
    sudoers_file = tmp_path / "sudoers_match"
    sudoers_file.write_text("%openhands ALL=(ALL) ALL\n", encoding="utf-8")

    result = _run_sudoers_cleanup(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "REMOVE" in result.stdout
    assert not sudoers_file.exists()


def test_sudoers_conditional_check(tmp_path):
    """The conditional should handle both no-match and matching-file cases."""
    result = _run_sudoers_cleanup(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "NO_MATCH_OK" in result.stdout

    sudoers_file = tmp_path / "match_file"
    sudoers_file.write_text("%openhands ALL=(ALL) ALL\n", encoding="utf-8")

    result = _run_sudoers_cleanup(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "REMOVE" in result.stdout
    assert not sudoers_file.exists()
