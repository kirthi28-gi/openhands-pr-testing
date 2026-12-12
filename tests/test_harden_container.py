"""Regression tests for ``harden_container``.

``harden_container`` runs immediately after the agent-server starts, and on
the stock image it could never succeed -- two independent checks failed
unconditionally:

1. **Sudoers**: the stock image ships ``openhands ALL=(ALL) NOPASSWD:ALL`` in
   ``/etc/sudoers``. The script *verified* that no grant survives but never
   revoked one first, so the check could only ever fire::

       [hardening-debug] ERROR: openhands user has sudoers entry in /etc/sudoers

   Now the grant is revoked first (a revoke only ever hardens the
   container), the edited file is re-validated with ``visudo`` when
   available, and the fail-closed verification still runs afterwards.

2. **Trusted directory access**: the check wrapped a permission test in
   ``... && echo EXISTS || echo NOT_FOUND`` and then tested the *exit
   status* of that command -- but ``echo`` always succeeds, so the branch
   fired even when the runner was correctly denied::

       [hardening-debug] ERROR: Runner can access /var/lib/openhands/conversations

   The condition is now the permission probe's own exit status, so it fails
   closed only when the runner really can read, write or traverse the store.

Docker-backed tests skip when Docker or the image is unavailable.
"""

from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import sandbox_command_isolation as sci  # noqa: E402

IMAGE = os.environ.get(
    "OPENHANDS_SERVER_IMAGE", "ghcr.io/openhands/agent-server:latest-python"
)


def _run(cmd, timeout=300):
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=False
    )


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return _run(["docker", "info"], timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _image_available() -> bool:
    if not _docker_available():
        return False
    return _run(["docker", "image", "inspect", IMAGE], timeout=60).returncode == 0


requires_image = pytest.mark.skipif(
    not _image_available(), reason=f"image {IMAGE} is not available locally"
)


# ---------------------------------------------------------------------------
# Source-level guards: these two checks must never regress to always-fail
# ---------------------------------------------------------------------------


def test_hardening_revokes_sudoers_grant_before_verifying_it():
    """Ordering guard: revoke first, then the fail-closed verification.

    Swapping these two blocks is exactly the regression this pins: the check
    then fires on the stock image's NOPASSWD line no matter what.
    """
    source = inspect.getsource(sci.harden_container)
    revoke = source.index("Revoked runner grants")
    verify = source.index("ERROR: openhands user has sudoers entry in /etc/sudoers")
    assert revoke < verify, "the sudo grant must be revoked before it is verified"


def test_hardening_sudoers_verification_still_fails_closed():
    """Revoking must not simply delete the check."""
    source = inspect.getsource(sci.harden_container)
    assert 'grep -q "^[[:space:]]*openhands[[:space:]]" /etc/sudoers' in source
    assert "ERROR: sudoers files still grant the runner" in source
    assert "Sudoers configuration is clean" in source


def test_trusted_dir_access_check_tests_the_probe_exit_status():
    """The runner-access check must test access, not the echo's status.

    ``test ... && echo EXISTS || echo NOT_FOUND`` always exits 0, so
    hardening failed even when the store was correctly locked down.
    """
    source = inspect.getsource(sci.harden_container)
    assert "&& echo EXISTS || echo NOT_FOUND" not in source, (
        "the access check ended in echo, which always succeeds and made "
        "harden_container fail unconditionally"
    )
    # The condition is the permission probe itself.
    assert (
        'su -s /bin/bash openhands -c "test -r /var/lib/openhands/conversations '
        "|| test -w /var/lib/openhands/conversations "
        '|| test -x /var/lib/openhands/conversations"' in source
    )
    assert "ERROR: Runner can access /var/lib/openhands/conversations" in source


# ---------------------------------------------------------------------------
# End-to-end: harden a root-started container of the stock image
# ---------------------------------------------------------------------------


@requires_image
def test_harden_container_passes_on_stock_image_with_trusted_mount(tmp_path):
    """Harden the container exactly the way generate_tests._main does.

    Before the fixes this raised RuntimeError at the sudoers verification
    (grant present) and then at the trusted-directory access check (echo
    semantics), even though the container and mount were set up correctly.
    """
    conv = tmp_path / "trusted-conversations"
    sci.prepare_trusted_conversations_dir(conv, image=IMAGE)

    name = f"harden-e2e-{os.getpid()}"
    _run(["docker", "rm", "-f", name])
    start = _run(
        [
            "docker",
            "run",
            "-d",
            "--user",
            "root",
            "--name",
            name,
            "--entrypoint",
            "sleep",
            "-v",
            f"{conv}:{sci.TRUSTED_CONVERSATIONS_PATH}:rw",
            IMAGE,
            "infinity",
        ]
    )
    assert start.returncode == 0, start.stderr
    try:
        info = sci.harden_container(name)

        # The isolation model holds: agent as root, untrusted runner as the
        # unprivileged openhands user, different uids.
        assert info["AGENT_UID"] == "0"
        assert info["RUNNER_UID"] == str(sci.RUNNER_UID)
        assert info["AGENT_UID"] != info["RUNNER_UID"]

        # The NOPASSWD grant is gone and the runner really cannot sudo.
        grant = _run(
            [
                "docker",
                "exec",
                name,
                "sh",
                "-c",
                "grep -c '^openhands' /etc/sudoers || true",
            ]
        )
        assert grant.stdout.strip() in ("0", ""), grant.stdout

        sudo_probe = _run(
            [
                "docker",
                "exec",
                "-u",
                sci.RUNNER_USER,
                name,
                "sh",
                "-c",
                "sudo -n true",
            ]
        )
        assert sudo_probe.returncode != 0, "the untrusted runner can invoke sudo"
        assert "password is required" in (sudo_probe.stdout + sudo_probe.stderr)

        group_probe = _run(
            [
                "docker",
                "exec",
                name,
                "sh",
                "-c",
                "id -Gn openhands | tr ' ' '\\n' | grep -cx sudo || true",
            ]
        )
        assert group_probe.stdout.strip() == "0"

        # The trusted store is usable by the agent (root) and by nobody else.
        agent_read = _run(
            [
                "docker",
                "exec",
                name,
                "sh",
                "-c",
                f"test -r {sci.TRUSTED_CONVERSATIONS_PATH} && echo READABLE",
            ]
        )
        assert "READABLE" in agent_read.stdout, agent_read.stderr

        runner_read = _run(
            [
                "docker",
                "exec",
                "-u",
                sci.RUNNER_USER,
                name,
                "sh",
                "-c",
                f"test -r {sci.TRUSTED_CONVERSATIONS_PATH}",
            ]
        )
        assert runner_read.returncode != 0, "the untrusted runner can read the store"
    finally:
        _run(["docker", "rm", "-f", name])
        try:
            sci.restore_host_ownership(tmp_path, image=IMAGE)
        except Exception:  # noqa: BLE001 - best effort before pytest cleanup
            pass
