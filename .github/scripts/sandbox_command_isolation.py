"""OS-level isolation between the trusted agent server and untrusted PR commands.

The agent-server image runs as root in this hardened mode. Untrusted command
paths run as the pre-existing unprivileged ``openhands`` user (uid 10001 in the
stock image). The SDK's TerminalTool/tmux backend only supports ``su`` for the
``root`` and ``openhands`` usernames, so ``openhands`` is the unprivileged
runner required by the SDK. The real OpenAI API key never enters the
container; the gateway token is present in agent config and must not be
readable by untrusted commands.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

RUNNER_USER = "openhands"
RUNNER_UID = 10001
TRUSTED_CONVERSATIONS_PATH = "/var/lib/openhands/conversations"
TRUSTED_SECRETS_DIR = "/var/lib/openhands/secrets"
# Gateway CA container path - removed (direct OpenAI API)


def _docker_exec(container_id: str, command: str, *, user: str = "root", timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-u", user, container_id, "bash", "-lc", command],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _docker_exec_checked(container_id: str, command: str, *, user: str = "root", timeout: int = 120) -> str:
    print(f"[sandbox-debug] Running container setup command as {user}", flush=True)
    result = _docker_exec(container_id, command, user=user, timeout=timeout)

    if result.returncode != 0:
        stdout = (result.stdout or "")[-8000:]
        stderr = (result.stderr or "")[-8000:]
        print(f"[sandbox-debug] Command exit code: {result.returncode}", flush=True)
        print(f"[sandbox-debug] Command stdout:\n{stdout}", flush=True)
        print(f"[sandbox-debug] Command stderr:\n{stderr}", flush=True)
        print(f"[sandbox-debug] Full command:\n{command}", flush=True)

        raise RuntimeError(
            f"Container setup command failed (exit {result.returncode}). "
            "See sandbox-debug output above."
        )

    print("[sandbox-debug] Container setup command succeeded", flush=True)
    return result.stdout


def resolve_container_id(workspace) -> str:
    for attribute in ("_container_id", "container_id"):
        value = getattr(workspace, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise RuntimeError("Sandbox container id is unavailable for container hardening "
        "(_container_id/container_id not found)")


def harden_container(container_id: str) -> dict:
    """Create/lock down the unprivileged runner and trusted storage paths.

    Runs as root inside the container. Fails closed on any error.
    """
    script = r"""
set -euo pipefail
set -x

# Ensure runner user exists. The stock image already has 'openhands'; keep it,
# but make sure it is a real unprivileged user we control.
if ! id openhands >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash --uid 10001 openhands
fi

# Remove sudo/capability escalation paths for the runner.
echo "[hardening-debug] openhands user:"
id openhands || true
echo "[hardening-debug] sudo group:"
getent group sudo || true
echo "[hardening-debug] deluser command:"
command -v deluser || true

if getent group sudo >/dev/null 2>&1; then
  deluser openhands sudo >/dev/null 2>&1 || true
fi

# Verify runner is NOT a member of the sudo group after removal.
if getent group sudo >/dev/null 2>&1; then
  RUNNER_GROUPS=$(id -Gn openhands | tr ' ' ',')
  if echo "$RUNNER_GROUPS" | grep -qw "sudo"; then
    echo "[hardening-debug] ERROR: Runner is a member of the sudo group"
    exit 1
  fi
  echo "[hardening-debug] Runner is NOT a member of the sudo group"
else
  echo "[hardening-debug] No sudo group found, continuing"
fi
if [ -f /etc/sudoers.d/openhands ]; then
  rm -f /etc/sudoers.d/openhands
fi
# Remove any sudoers entries granting openhands access.
if [ -d /etc/sudoers.d ]; then
  find /etc/sudoers.d -type f -exec sh -c '
    set -e
    for file do
      if grep -q "openhands" "$file"; then
        rm -f -- "$file"
      fi
    done
  ' sh {} +
fi
if [ -f /etc/sudoers ]; then
  sed -i '/^[[:space:]]*openhands\b/d' /etc/sudoers || true
fi

# Trusted conversation/config storage: root-only, outside /workspace.
mkdir -p /var/lib/openhands/conversations
chmod 700 /var/lib/openhands /var/lib/openhands/conversations
chown root:root /var/lib/openhands /var/lib/openhands/conversations

# Trusted secrets dir (no secrets written by default; exists for defense in depth).
mkdir -p /var/lib/openhands/secrets
chmod 700 /var/lib/openhands/secrets
chown root:root /var/lib/openhands/secrets

# Workspace must be readable/writable by runner but not contain trusted config.
# Agent server runs as root; runner as openhands. Files created by root must
# remain writable by runner for test execution and caches.
mkdir -p /workspace

# Preserve the root-owned, read-only CA certificate mount.
chown openhands:openhands /workspace
chmod 775 /workspace
chmod g+s /workspace || true

find /workspace -mindepth 1 -maxdepth 1 \
  ! -name 'oh-llm-gateway-ca.pem' \
  -exec chown -R openhands:openhands {} +

if command -v setfacl >/dev/null 2>&1; then
  find /workspace -mindepth 1 -maxdepth 1 \
    ! -name 'oh-llm-gateway-ca.pem' \
    -exec setfacl -R -m u:openhands:rwx -m u:root:rwx {} +
  find /workspace -mindepth 1 -maxdepth 1 \
    ! -name 'oh-llm-gateway-ca.pem' \
    -exec setfacl -R -d -m u:openhands:rwx -m u:root:rwx {} +
fi

# Lock down common sensitive paths if they exist.
for p in /run/secrets /var/run/secrets; do
  if [ -e "$p" ]; then
    chmod o-rwx "$p" || true
  fi
done

# Ensure runner home is not a place where trusted config is stored.
mkdir -p /home/openhands
chown openhands:openhands /home/openhands
chmod 750 /home/openhands

# Report identities.
echo "AGENT_UID=$(id -u)"
echo "AGENT_GID=$(id -g)"
echo "RUNNER_UID=$(id -u openhands)"
echo "RUNNER_GID=$(id -g openhands)"
echo "RUNNER_GROUPS=$(id -Gn openhands)"
"""
    output = _docker_exec_checked(container_id, script, user="root", timeout=180)
    info = {}
    for line in output.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    return info


def ensure_workspace_writable(workspace) -> None:
    """Ensure runner can read/write /workspace after root-authored operations."""
    container_id = resolve_container_id(workspace)
    script = r"""
set -euo pipefail
chown openhands:openhands /workspace
chmod 775 /workspace

find /workspace -mindepth 1 -maxdepth 1 \
  ! -name 'oh-llm-gateway-ca.pem' \
  -exec chown -R openhands:openhands {} +

find /workspace -mindepth 1 -maxdepth 1 \
  ! -name 'oh-llm-gateway-ca.pem' \
  -exec chmod -R ug+rwX {} +

find /workspace -mindepth 1 -maxdepth 1 \
  ! -name 'oh-llm-gateway-ca.pem' \
  -type d -exec chmod -R g+s {} + 2>/dev/null || true

if command -v setfacl >/dev/null 2>&1; then
  find /workspace -mindepth 1 -maxdepth 1 \
    ! -name 'oh-llm-gateway-ca.pem' \
    -exec setfacl -R -m u:openhands:rwx -m u:root:rwx {} +
  find /workspace -mindepth 1 -maxdepth 1 \
    ! -name 'oh-llm-gateway-ca.pem' \
    -exec setfacl -R -d -m u:openhands:rwx -m u:root:rwx {} +
fi
"""
    _docker_exec_checked(container_id, script, user="root", timeout=180)


def trusted_command(command: str) -> str:
    """Marker/wrapper for trusted host-authored commands.

    Trusted commands run as the agent-server user (root in hardened mode) via
    the normal workspace.execute_command channel. This wrapper does not change
    user - it exists to make call sites explicit and auditable.
    """
    return command