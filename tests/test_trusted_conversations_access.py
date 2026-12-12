"""Regression tests for trusted-conversations startup access.

The agent-server lists ``/var/lib/openhands/conversations`` on start-up. The
host directory is a scratch directory created by the unprivileged CI job user
with mode ``0700``, while the container starts as the image's configured user
(``openhands``, uid 10001 in the stock image) unless ``--user root`` is
injected. When those identities differ the agent-server dies with::

    PermissionError: [Errno 13] Permission denied: '/var/lib/openhands/conversations'

The fix has three parts, each pinned here:

1. ``docker run`` is rewritten to start the container as root through *both*
   SDK entry points (``execute_command`` up to 1.66, private ``_run_docker``
   from 1.67 on -- CI installs the latest SDK, so only patching the former
   silently stops applying).
2. The mount directory's owner is chosen from the image's *actual* runtime
   user (read from the image, never assumed) so that the hardened agent uid
   can use the store while the untrusted runner -- which for the stock image
   is the very uid the image itself runs as (10001) -- never can. The mode
   stays ``0700`` (never widened to ``0777``).
3. The running container is re-checked and fails closed when it would share
   the untrusted runner's uid.

Docker-backed tests skip when Docker or the image is unavailable; the unit
tests always run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import generate_tests as gt  # noqa: E402
import sandbox_command_isolation as sci  # noqa: E402

IMAGE = os.environ.get(
    "OPENHANDS_SERVER_IMAGE", "ghcr.io/openhands/agent-server:latest-python"
)


def _run(cmd, timeout=120):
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


DOCKER_AVAILABLE = _docker_available()
IMAGE_AVAILABLE = _image_available()

requires_docker = pytest.mark.skipif(
    not DOCKER_AVAILABLE, reason="docker is not available"
)
requires_image = pytest.mark.skipif(
    not IMAGE_AVAILABLE, reason=f"image {IMAGE} is not available locally"
)


@pytest.fixture
def conv_dir(tmp_path):
    """A prepared trusted-conversations directory.

    ``prepare_trusted_conversations_dir`` hands the directory to the
    container's runtime user, so ownership is handed back afterwards --
    otherwise the test's temp tree can no longer be deleted by pytest.
    """
    conv = tmp_path / "trusted-conversations"
    sci.prepare_trusted_conversations_dir(conv, image=IMAGE)
    yield conv
    try:
        sci.restore_host_ownership(tmp_path, image=IMAGE)
    except Exception:  # noqa: BLE001 - never fail a passing test in teardown
        pass


# ---------------------------------------------------------------------------
# 1. docker run is rewritten to start the container as root
# ---------------------------------------------------------------------------


def test_inject_root_user_adds_user_flag_to_docker_run():
    cmd = ["docker", "run", "-d", "--rm", "--name", "x", "img", "--port", "8000"]
    injected = gt._inject_root_user(cmd)
    assert injected[0:3] == ["docker", "run", "-d"]
    assert injected[injected.index("--user") + 1] == "root"
    # Image and server args are untouched.
    assert injected[-3:] == ["img", "--port", "8000"]
    # The original list is not mutated in place.
    assert "--user" not in cmd


def test_inject_root_user_keeps_an_explicit_user():
    cmd = ["docker", "run", "-d", "--user", "1234:1234", "img"]
    assert gt._inject_root_user(cmd) == cmd


def test_inject_root_user_leaves_non_run_commands_alone():
    for cmd in (
        ["docker", "inspect", "-f", "{{.State.Running}}", "cid"],
        ["docker", "logs", "-f", "cid"],
        ["docker", "exec", "cid", "id", "-u"],
        ["ls", "-la"],
        "docker run -d img",
    ):
        assert gt._inject_root_user(cmd) == cmd


def test_inject_root_user_works_without_detach_flag():
    # Some SDK versions build the run command without -d; the flag must still
    # land before the image argument.
    cmd = ["docker", "run", "--rm", "img", "--port", "8000"]
    injected = gt._inject_root_user(cmd)
    assert injected[2:4] == ["--user", "root"]


def test_patch_wraps_execute_command_and_run_docker(monkeypatch):
    """Both SDK entry points must inject --user root (1.65 and 1.68+)."""
    seen: list[list[str]] = []

    def execute_command(cmd, *args, **kwargs):
        seen.append(list(cmd))
        return "exec-result"

    def _run_docker(cmd, env):
        seen.append(list(cmd))
        return "run-docker-result"

    fake = SimpleNamespace(execute_command=execute_command, _run_docker=_run_docker)
    monkeypatch.setattr(gt, "_docker_workspace_mod", fake, raising=False)

    gt._patch_docker_workspace_run_as_root()

    cmd = ["docker", "run", "-d", "--rm", "img"]
    assert fake.execute_command(cmd) == "exec-result"
    assert fake._run_docker(cmd, {}) == "run-docker-result"

    assert len(seen) == 2
    for recorded in seen:
        assert recorded[recorded.index("--user") + 1] == "root"


def test_patch_is_idempotent(monkeypatch):
    fake = SimpleNamespace(
        execute_command=lambda cmd, *a, **k: cmd,
        _run_docker=lambda cmd, env: cmd,
    )
    monkeypatch.setattr(gt, "_docker_workspace_mod", fake, raising=False)

    gt._patch_docker_workspace_run_as_root()
    first_exec = fake.execute_command
    first_run = fake._run_docker
    gt._patch_docker_workspace_run_as_root()

    assert fake.execute_command is first_exec
    assert fake._run_docker is first_run
    # Applied exactly once: no double --user insertion.
    out = fake.execute_command(["docker", "run", "-d", "img"])
    assert out.count("--user") == 1


# ---------------------------------------------------------------------------
# 2. The mount directory owner comes from the image, not from an assumption
# ---------------------------------------------------------------------------


@requires_image
def test_resolve_image_runtime_user_matches_actual_image_user():
    """The container uid/gid is read from the image, never assumed."""
    uid, gid = sci.resolve_image_runtime_user(IMAGE)

    # Authoritative answer: run `id` with the image's own default user.
    probe = _run(
        ["docker", "run", "--rm", "--entrypoint", "sh", IMAGE, "-c", "id -u; id -g"]
    )
    assert probe.returncode == 0, probe.stderr
    lines = probe.stdout.split()
    assert (uid, gid) == (int(lines[0]), int(lines[1]))

    # Cross-check against the image's configured USER: a named user must
    # resolve to the same uid inside the image.
    configured = _run(
        ["docker", "image", "inspect", "--format", "{{.Config.User}}", IMAGE]
    ).stdout.strip()
    if configured.isdigit():
        assert uid == int(configured)
    elif configured:
        name_probe = _run(
            [
                "docker",
                "run",
                "--rm",
                "--entrypoint",
                "sh",
                IMAGE,
                "-c",
                f"id -u {configured}",
            ]
        )
        assert name_probe.returncode == 0, name_probe.stderr
        assert uid == int(name_probe.stdout.strip())


def expected_owner() -> tuple[int, int]:
    """The owner ``prepare_trusted_conversations_dir`` must choose.

    Mirrors the documented rule: the image's runtime user when it is neither
    root nor the untrusted runner, root otherwise.
    """
    image_uid, image_gid = sci.resolve_image_runtime_user(IMAGE)
    if image_uid not in (0, sci.RUNNER_UID):
        return (image_uid, image_gid)
    return (0, 0)


@requires_image
def test_prepared_directory_owner_never_hands_store_to_runner(conv_dir):
    """Ownership must let the hardened agent uid in and keep the runner out.

    For the stock image the image's own runtime user *is* the runner
    (openhands, uid 10001), so handing the store to "the container user"
    would give untrusted PR commands access to trusted session state -- and
    ``harden_container`` rejects it with "Runner can access
    /var/lib/openhands/conversations".
    """
    stat = conv_dir.stat()
    assert (stat.st_uid, stat.st_gid) == expected_owner()
    # The untrusted runner must never own (and therefore be able to read)
    # the trusted store.
    assert (stat.st_uid, stat.st_gid) != (sci.RUNNER_UID, sci.RUNNER_UID)
    # Access is granted by ownership, not by widening the mode.
    assert stat.st_mode & 0o777 == 0o700


@requires_image
def test_container_runtime_user_can_use_prepared_directory(conv_dir):
    """The exact failure mode of the bug: listdir + create from the container.

    The hardened agent-server runs as root (``--user root`` injection), so
    root must be able to use the store, while the untrusted runner -- the
    uid the stock image itself runs as -- must be denied.
    """
    probe = _run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            "--user",
            "root",
            "-v",
            f"{conv_dir}:/mnt",
            IMAGE,
            "-c",
            (
                "ls -a /mnt && touch /mnt/created-by-container && "
                "test -f /mnt/created-by-container && echo OK"
            ),
        ]
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "OK" in probe.stdout

    if expected_owner() == (sci.RUNNER_UID, sci.RUNNER_UID):
        pytest.fail("the trusted store was handed to the untrusted runner")
    runner_probe = _run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            "--user",
            f"{sci.RUNNER_UID}:{sci.RUNNER_UID}",
            "-v",
            f"{conv_dir}:/mnt",
            IMAGE,
            "-c",
            "ls -a /mnt",
        ]
    )
    assert runner_probe.returncode != 0, "the untrusted runner could read the store"
    assert "Permission denied" in (runner_probe.stdout + runner_probe.stderr)


@requires_image
def test_prepared_directory_is_not_world_accessible(conv_dir):
    """Regression guard: the fix must not chmod 777 the trusted store."""
    probe = _run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            "--user",
            "12345:12345",
            "-v",
            f"{conv_dir}:/mnt",
            IMAGE,
            "-c",
            "ls -a /mnt",
        ]
    )
    assert probe.returncode != 0, "an unrelated uid could read the trusted store"
    assert "Permission denied" in (probe.stdout + probe.stderr)


@requires_image
def test_restore_host_ownership_makes_tree_deletable(tmp_path, conv_dir):
    """harden_container re-owns the mount to root; the job user must still be
    able to delete its own scratch tree afterwards."""
    if os.geteuid() == 0:
        pytest.skip("running as root: ownership restore is a no-op")
    assert conv_dir.stat().st_uid != os.geteuid(), "test setup: owner did not change"
    assert sci.needs_ownership_restore(tmp_path) is True

    sci.restore_host_ownership(tmp_path, image=IMAGE)

    assert (conv_dir.stat().st_uid, conv_dir.stat().st_gid) == (
        os.geteuid(),
        os.getegid(),
    )
    shutil.rmtree(tmp_path)  # must not raise PermissionError


def test_needs_ownership_restore_is_clean_for_untouched_tree(tmp_path):
    assert sci.needs_ownership_restore(tmp_path) is False
    # Missing paths are treated as clean so cleanup never fails on them.
    assert sci.needs_ownership_restore(tmp_path / "missing") is False


# ---------------------------------------------------------------------------
# 3. The running container is re-checked and fails closed
# ---------------------------------------------------------------------------


def _fake_run_host(responses):
    def runner(cmd, *, timeout=600):
        key = " ".join(cmd[:3])
        for prefix, result in responses.items():
            if key.startswith(prefix) or " ".join(cmd).startswith(prefix):
                return result
        raise AssertionError(f"unexpected command: {cmd}")

    return runner


def test_verify_access_rejects_container_running_as_untrusted_runner(monkeypatch):
    """If --user root injection stops applying, the container comes up as the
    image user (openhands = RUNNER_UID) and sharing that uid with untrusted
    PR commands must fail closed."""
    responses = {
        "docker inspect": SimpleNamespace(returncode=0, stdout="openhands\n", stderr=""),
        "docker exec": SimpleNamespace(returncode=0, stdout="10001\n", stderr=""),
    }
    monkeypatch.setattr(sci, "_run_host", _fake_run_host(responses))

    with pytest.raises(RuntimeError, match="untrusted runner"):
        sci.verify_trusted_conversations_access("cid")


def test_verify_access_reports_container_runtime_user(monkeypatch):
    responses = {
        "docker inspect": SimpleNamespace(returncode=0, stdout="root\n", stderr=""),
        "docker exec": SimpleNamespace(
            returncode=0, stdout="uid=0 entries=0\n", stderr=""
        ),
    }

    def runner(cmd, *, timeout=600):
        joined = " ".join(cmd)
        if joined.startswith("docker inspect"):
            return responses["docker inspect"]
        if joined.startswith("docker exec") and cmd[-2:] == ["id", "-u"]:
            return SimpleNamespace(returncode=0, stdout="0\n", stderr="")
        if joined.startswith("docker exec"):
            return responses["docker exec"]
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(sci, "_run_host", runner)

    info = sci.verify_trusted_conversations_access("cid")
    assert info["uid"] == 0
    assert info["path"] == sci.TRUSTED_CONVERSATIONS_PATH
    assert "uid=0" in info["probe"]


def test_verify_access_fails_closed_when_probe_errors(monkeypatch):
    def runner(cmd, *, timeout=600):
        joined = " ".join(cmd)
        if joined.startswith("docker inspect"):
            return SimpleNamespace(returncode=0, stdout="root\n", stderr="")
        if joined.startswith("docker exec") and cmd[-2:] == ["id", "-u"]:
            return SimpleNamespace(returncode=0, stdout="0\n", stderr="")
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="PermissionError: [Errno 13] Permission denied",
        )

    monkeypatch.setattr(sci, "_run_host", runner)

    with pytest.raises(RuntimeError, match="Permission denied"):
        sci.verify_trusted_conversations_access("cid")


# ---------------------------------------------------------------------------
# End-to-end: the agent-server actually starts against the mount
# ---------------------------------------------------------------------------


@requires_image
def test_agent_server_starts_with_trusted_conversations_mount(monkeypatch):
    """Full start-up path used by generate_tests._main.

    Replays: prepare the mount directory, patch the workspace to start the
    container as root, construct the DockerWorkspace with the mount, and
    verify the agent-server came up without a PermissionError.
    """
    monkeypatch.setenv("OH_SESSION_API_KEYS_0", "e2e" + "0" * 61)
    monkeypatch.setenv("OH_CONVERSATIONS_PATH", sci.TRUSTED_CONVERSATIONS_PATH)
    gt._patch_docker_workspace_run_as_root()

    scratch = Path(tempfile.mkdtemp(prefix="conv-e2e-"))
    try:
        conv = scratch / "trusted-conversations"
        sci.prepare_trusted_conversations_dir(conv, image=IMAGE)

        workspace = gt.DockerWorkspace(
            server_image=IMAGE,
            platform="linux/amd64",
            forward_env=["OH_CONVERSATIONS_PATH", "OH_SESSION_API_KEYS_0"],
            volumes=[f"{conv}:{sci.TRUSTED_CONVERSATIONS_PATH}:rw"],
            health_check_timeout=180,
        )
        try:
            container_id = workspace._container_id
            assert container_id

            configured = _run(
                ["docker", "inspect", "--format", "{{.Config.User}}", container_id]
            )
            assert configured.stdout.strip() == "root", (
                "container must start as root; --user injection is not applying "
                f"(configured user: {configured.stdout.strip()!r})"
            )

            access = sci.verify_trusted_conversations_access(container_id)
            assert access["uid"] != sci.RUNNER_UID

            logs = _run(["docker", "logs", container_id])
            combined = (logs.stdout or "") + (logs.stderr or "")
            assert "Permission denied" not in combined, combined[-4000:]
        finally:
            workspace.cleanup()
    finally:
        # harden_container-style re-owning must not strand the scratch tree.
        try:
            sci.restore_host_ownership(scratch, image=IMAGE)
        except Exception:  # noqa: BLE001 - best effort before rmtree
            pass
        shutil.rmtree(scratch, ignore_errors=True)
