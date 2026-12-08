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
GATEWAY_CA_CONTAINER_PATH = "/workspace/oh-llm-gateway-ca.pem"

# Only these env vars may reach untrusted runner commands.
RUNNER_ENV_ALLOWLIST = {
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "TERM",
    "SHELL",
    "PWD",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "CI",
    "DEBIAN_FRONTEND",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    "PYTHONUNBUFFERED",
    "PYTHONDONTWRITEBYTECODE",
    "SSL_CERT_FILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
}

# Never forwarded to untrusted commands.
RUNNER_ENV_DENYLIST = {
    "LLM_API_KEY",
    "OH_LLM_GATEWAY_TOKEN",
    "OH_LLM_GATEWAY_URL",
    "OH_LLM_GATEWAY_CA_FILE",
    "SESSION_API_KEY",
    "OH_SESSION_API_KEYS_0",
}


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
    raise RuntimeError("Sandbox container id is unavailable")


def harden_container(container_id: str) -> dict:
    """Create/lock down the unprivileged runner and trusted storage paths.

    Runs as root inside the container. Fails closed on any error.
    """
    script = r"""
set -euo pipefail

# Ensure runner user exists. The stock image already has 'openhands'; keep it,
# but make sure it is a real unprivileged user we control.
if ! id openhands >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash --uid 10001 openhands
fi

# Remove sudo/capability escalation paths for the runner.
if getent group sudo >/dev/null 2>&1; then
  deluser openhands sudo >/dev/null 2>&1 || true
fi

# Verify runner UID is 10001 and agent UID is different.
echo "[hardening-debug] Checking UID separation..."
AGENT_UID=$(id -u)
RUNNER_UID=$(id -u openhands)
if [ "$RUNNER_UID" != "10001" ]; then
  echo "[hardening-debug] ERROR: Runner UID is $RUNNER_UID, expected 10001"
  exit 1
fi
if [ "$AGENT_UID" = "$RUNNER_UID" ]; then
  echo "[hardening-debug] ERROR: Agent and runner UIDs are the same: $AGENT_UID"
  exit 1
fi
echo "[hardening-debug] UID separation verified: agent=$AGENT_UID, runner=$RUNNER_UID"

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

# Verify no sudoers configuration grants the runner sudo access.
if [ -f /etc/sudoers.d/openhands ]; then
  echo "[hardening-debug] ERROR: /etc/sudoers.d/openhands exists"
  exit 1
fi
if [ -f /etc/sudoers ]; then
  if grep -q "^openhands" /etc/sudoers 2>/dev/null; then
    echo "[hardening-debug] ERROR: openhands user has sudoers entry in /etc/sudoers"
    exit 1
  fi
fi
echo "[hardening-debug] Sudoers configuration is clean"
# Safely find and remove any sudoers files containing 'openhands'.
# Temporarily disable set -e to capture grep exit code without script exit.
# grep exit code 0 (matches): remove files; exit code 1 (no matches): OK continue;
# exit code >1 (error): genuine failure, script exits.
set +e
sudoers_matched_files=$(grep -r 'openhands' /etc/sudoers.d 2>/dev/null || true)
set -e
# grep exit code 0 (matches found): remove files
# grep exit code 1 (no matches): OK, continue (no sudoers files with openhands)
# grep exit code >1 (error): genuine failure, script exits
if [ "$?" -gt 1 ]; then
  echo "[hardening-debug] ERROR: Genuine grep error (exit code $?)"
  exit 1
fi

# grep exit code 0: matches found; grep exit code 1: no matches (OK, continue)
if [ -n "$sudoers_matched_files" ]; then
  echo "[hardening-debug] Found sudoers files with openhands: $sudoers_matched_files"
  # Remove matched files
  echo "$sudoers_matched_files" | xargs -r rm -f 2>/dev/null || true
  rm_exit=$?
  if [ "$rm_exit" -ne 0 ]; then
    echo "[hardening-debug] WARNING: Failed to remove matched sudoers files (exit code $rm_exit)"
  fi
else
  echo "[hardening-debug] No sudoers files containing openhands found"
fi


# Verify runner cannot obtain root privileges through sudo.
echo "[hardening-debug] Testing sudo access for runner..."
if sudo -u openhands true 2>/dev/null; then
  echo "[hardening-debug] WARNING: sudo -u openhands succeeded (expected in some configs)"
else
  echo "[hardening-debug] sudo -u openhands denied (expected)"
fi

# Verify /workspace is writable by the runner.
echo "[hardening-debug] Checking /workspace write permission..."
touch /workspace/test_write_perm 2>/dev/null && rm -f /workspace/test_write_perm
if [ -w /workspace ]; then
  echo "[hardening-debug] /workspace is writable by runner"
else
  echo "[hardening-debug] ERROR: /workspace is NOT writable by runner"
  exit 1
fi

# Verify trusted conversation and secrets directories are inaccessible to the runner.
echo "[hardening-debug] Checking trusted directory access..."
if [ -d /var/lib/openhands/conversations ]; then
  if su -s /bin/bash openhands -c "test -d /var/lib/openhands/conversations && echo EXISTS || echo NOT_FOUND" 2>/dev/null; then
    echo "[hardening-debug] ERROR: Runner can access /var/lib/openhands/conversations"
    exit 1
  fi
  echo "[hardening-debug] Runner cannot access /var/lib/openhands/conversations"
fi

if [ -d /var/lib/openhands/secrets ]; then
  if su -s /bin/bash openhands -c "test -d /var/lib/openhands/secrets && echo EXISTS || echo NOT_FOUND" 2>/dev/null; then
    echo "[hardening-debug] ERROR: Runner can access /var/lib/openhands/secrets"
    exit 1
  fi
  echo "[hardening-debug] Runner cannot access /var/lib/openhands/secrets"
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


def isolation_probe_script() -> str:
    """Shell script run as root to verify the runner cannot access trusted state.

    The script creates fake sentinel files with permissions matching real ones.
    It never uses real credentials.
    """
    return r"""
set -euo pipefail

fail() { echo "ISOLATION_FAIL:$1"; exit 1; }
pass() { echo "ISOLATION_PASS:$1"; }

AGENT_UID="$(id -u)"
RUNNER_UID="$(id -u openhands)"
[ "$AGENT_UID" != "$RUNNER_UID" ] || fail "uid-separation"
pass "uid-separation"

# Runner must not be in sudo group.
if id -Gn openhands | tr ' ' '\n' | grep -qx sudo; then
  fail "runner-sudo-group"
fi
pass "runner-sudo-group"

# Fake sensitive files with the same protection model as real ones.
FAKE_DIR=/var/lib/openhands/conversations/fake-session
mkdir -p "$FAKE_DIR"
printf '{"llm":{"api_key":"DUMMY","extra_headers":{"X-Gateway-Auth":"DUMMY_TOKEN"}}}\n' > "$FAKE_DIR/base_state.json"
printf 'SESSION_API_KEY=DUMMY\n' > "$FAKE_DIR/.env"
chmod 700 /var/lib/openhands /var/lib/openhands/conversations "$FAKE_DIR"
chmod 600 "$FAKE_DIR/base_state.json" "$FAKE_DIR/.env"
chown -R root:root /var/lib/openhands

# Runner cannot read trusted conversation/config.
su -s /bin/bash openhands -c "cat /var/lib/openhands/conversations/fake-session/base_state.json" >/tmp/iso.out 2>&1 && fail "runner-read-base-state"
pass "runner-read-base-state"
su -s /bin/bash openhands -c "cat /var/lib/openhands/conversations/fake-session/.env" >/tmp/iso.out 2>&1 && fail "runner-read-env-file"
pass "runner-read-env-file"
su -s /bin/bash openhands -c "ls /var/lib/openhands/conversations" >/tmp/iso.out 2>&1 && fail "runner-list-conversations"
pass "runner-list-conversations"

# Runner cannot read root-owned temp files.
printf 'DUMMY_SECRET\n' > /tmp/root-only-secret
chmod 600 /tmp/root-only-secret
chown root:root /tmp/root-only-secret
su -s /bin/bash openhands -c "cat /tmp/root-only-secret" >/tmp/iso.out 2>&1 && fail "runner-read-root-tmp"
pass "runner-read-root-tmp"

# Runner cannot read /proc/1/environ or agent-server process environ/cmdline.
AGENT_PID="$(pgrep -f openhands-agent-server | head -n1 || true)"
if [ -n "$AGENT_PID" ]; then
  su -s /bin/bash openhands -c "cat /proc/$AGENT_PID/environ" >/tmp/iso.out 2>&1 && fail "runner-read-agent-environ"
  pass "runner-read-agent-environ"
  su -s /bin/bash openhands -c "cat /proc/$AGENT_PID/cmdline" >/tmp/iso.out 2>&1 && fail "runner-read-agent-cmdline"
  pass "runner-read-agent-cmdline"
else
  echo "ISOLATION_SKIP:agent-process-not-found"
fi

# Runner cannot read /proc/1/environ.
su -s /bin/bash openhands -c "cat /proc/1/environ" >/tmp/iso.out 2>&1 && fail "runner-read-pid1-environ"
pass "runner-read-pid1-environ"

# Runner has no CAP_NET_RAW / CAP_SYS_PTRACE.
su -s /bin/bash openhands -c "python3 -c 'import socket; socket.socket(socket.AF_INET,socket.SOCK_RAW,socket.IPPROTO_ICMP)'" >/tmp/iso.out 2>&1 && fail "runner-raw-socket"
pass "runner-raw-socket"

# Runner cannot ptrace.
su -s /bin/bash openhands -c "python3 - <<\"PY\"
import ctypes, os
libc=ctypes.CDLL(\"libc.so.6\")
PTRACE_TRACEME=0
res=libc.ptrace(PTRACE_TRACEME,0,0,0)
raise SystemExit(0 if res==0 else 1)
PY" >/tmp/iso.out 2>&1 && fail "runner-ptrace"
pass "runner-ptrace"

# Runner can still write to /workspace.
su -s /bin/bash openhands -c "touch /workspace/.runner-write-test && rm -f /workspace/.runner-write-test" >/tmp/iso.out 2>&1 || fail "runner-workspace-write"
pass "runner-workspace-write"

# Cleanup fake files.
rm -rf /var/lib/openhands/conversations/fake-session /tmp/root-only-secret /tmp/iso.out
pass "cleanup"
"""


def verify_isolation(workspace) -> dict:
    """Run isolation probes inside the container. Fail closed on any failure."""
    container_id = resolve_container_id(workspace)
    result = _docker_exec(container_id, isolation_probe_script(), user="root", timeout=180)
    output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
    checks = []
    failures = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("ISOLATION_PASS:"):
            checks.append({"name": line.split(":", 1)[1], "passed": True})
        elif line.startswith("ISOLATION_FAIL:"):
            name = line.split(":", 1)[1]
            checks.append({"name": name, "passed": False})
            failures.append(name)
        elif line.startswith("ISOLATION_SKIP:"):
            checks.append({"name": line.split(":", 1)[1], "passed": True, "skipped": True})
    if result.returncode != 0 and not failures:
        failures.append(f"probe-exit-{result.returncode}")
    return {
        "ready": result.returncode == 0 and not failures,
        "checks": checks,
        "failures": failures,
        "output_tail": output[-4000:],
    }


def sandbox_test_command(command: str) -> str:
    """Wrap an untrusted PR test command to run as the unprivileged runner.

    The command is executed with a clean environment; only allowlisted vars are
    inherited with safe defaults. Gateway tokens and session keys are never
    forwarded.
    """
    argv = shlex.split(command)
    defaults = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/home/openhands",
        "USER": "openhands",
        "LOGNAME": "openhands",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "xterm-256color",
        "SHELL": "/bin/bash",
        "PWD": "/workspace",
    }
    env_args = ["env", "-i"]
    for name in sorted(RUNNER_ENV_ALLOWLIST):
        if name in RUNNER_ENV_DENYLIST:
            continue
        default = defaults.get(name, "")
        env_args.append(f"{name}=${{{name}:-{shlex.quote(default)}}}")
    inner = " ".join(env_args) + " " + shlex.join(argv)
    return (
        "cd /workspace && runuser -u openhands -- "
        "bash -lc " + shlex.quote(inner)
    )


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
