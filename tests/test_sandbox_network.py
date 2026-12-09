"""Tests for the trusted sandbox network setup and package proxy."""

import io
import os
import shlex
import socket
import subprocess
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


def test_create_network_uses_dedicated_ipv4_icc_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(sn, "network_exists", lambda: False)
    monkeypatch.setattr(
        sn, "run", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0)
    )

    sn.create_network()

    assert calls
    command = calls[0][0]
    assert command[:3] == ["docker", "network", "create"]
    assert "--driver" in command and "bridge" in command
    assert "--subnet" in command and sn.SUBNET in command
    assert "--gateway" in command and sn.GATEWAY in command
    assert "com.docker.network.bridge.enable_icc=false" in command
    assert "--ipv6" not in command
    assert "--privileged" not in command
    assert command[-1] == sn.NETWORK_NAME


def test_configure_firewall_installs_fail_closed_rules_and_hooks(monkeypatch):
    calls = _record(monkeypatch, sn, "_iptables")
    monkeypatch.setattr(sn, "_chain_exists", lambda: False)

    sn.configure_firewall()

    flat = [list(args) for args, _ in calls]
    assert ["-N", sn.CHAIN] in flat
    assert any(
        "-d" in rule and sn.METADATA in rule and "DROP" in rule
        for rule in flat
    )
    assert any("ESTABLISHED,RELATED" in " ".join(rule) for rule in flat)
    assert any(
        "--dport" in rule and str(sn.PROXY_PORT) in rule and "ACCEPT" in rule
        for rule in flat
    )
    assert any(
        "-d" in rule and sn.GATEWAY in rule and "DROP" in rule
        for rule in flat
    )
    assert any(rule[-1] == "DROP" and "-j" in rule for rule in flat)
    assert any("DOCKER-USER" in rule for rule in flat)
    assert any("INPUT" in rule for rule in flat)


def test_gateway_networking_constants_are_exact():
    assert sn.LLM_GATEWAY_IP == "172.28.0.1"
    assert sn.LLM_GATEWAY_PORT == 4318
    assert sn.LLM_GATEWAY_IP == sn.GATEWAY
    assert sn.gateway_firewall_rule() == (
        "-s",
        sn.SUBNET,
        "-d",
        "172.28.0.1",
        "-p",
        "tcp",
        "--dport",
        "4318",
        "-j",
        "ACCEPT",
    )


def test_configure_firewall_gateway_rule_is_narrow_and_ordered(monkeypatch):
    calls = _record(monkeypatch, sn, "_iptables")
    monkeypatch.setattr(sn, "_chain_exists", lambda: False)

    sn.configure_firewall()

    flat = [list(args) for args, _ in calls]
    gateway_rule = ["-A", sn.CHAIN, *sn.gateway_firewall_rule()]
    assert gateway_rule in flat

    gateway_index = flat.index(gateway_rule)
    gateway_drop = ["-A", sn.CHAIN, "-d", sn.GATEWAY, "-j", "DROP"]
    global_drop = ["-A", sn.CHAIN, "-j", "DROP"]
    assert gateway_drop in flat and global_drop in flat
    assert gateway_index < flat.index(gateway_drop)
    assert gateway_index < flat.index(global_drop)

    metadata_index = next(
        index
        for index, rule in enumerate(flat)
        if sn.METADATA in rule and "DROP" in rule
    )
    assert metadata_index < gateway_index

    for rule in flat:
        if "ACCEPT" in rule:
            joined = " ".join(rule)
            assert "ESTABLISHED,RELATED" in joined or (
                "-d" in rule and "--dport" in rule
            )

    rule_text = " ".join(gateway_rule)
    for forbidden in ("0.0.0.0/0", "::/0", "169.254.169.254", "53"):
        assert forbidden not in rule_text


def test_configure_firewall_is_idempotent(monkeypatch):
    calls = _record(monkeypatch, sn, "_iptables")
    monkeypatch.setattr(sn, "_chain_exists", lambda: True)

    sn.configure_firewall()
    sn.configure_firewall()

    assert not [args for args, _ in calls if args[0] == "-I"]
    accepts = [
        args
        for args, _ in calls
        if args[:2] == ("-A", sn.CHAIN) and args[-2:] == ("-j", "ACCEPT")
    ]
    # The chain is flushed and rebuilt on each call; idempotency means the
    # DOCKER-USER/INPUT jumps are not duplicated.
    assert len(accepts) == 6


def test_gateway_target_mismatch_fails_closed(monkeypatch, tmp_path):
    _record(monkeypatch, sn, "_iptables")
    monkeypatch.setattr(sn, "_chain_exists", lambda: True)
    monkeypatch.setattr(sn, "LLM_GATEWAY_IP", "10.0.0.5")
    with pytest.raises(RuntimeError, match="must match"):
        sn.configure_firewall()
    with pytest.raises(RuntimeError, match="must match"):
        sn.write_github_env(str(tmp_path / "github_env"))


def test_write_github_env_sets_network_and_proxy(tmp_path):
    env_file = tmp_path / "github_env"

    sn.write_github_env(str(env_file))

    content = env_file.read_text(encoding="utf-8")
    assert f"OH_SANDBOX_NETWORK={sn.NETWORK_NAME}" in content
    assert f"OH_SANDBOX_SUBNET={sn.SUBNET}" in content
    assert f"OH_SANDBOX_GATEWAY={sn.GATEWAY}" in content
    assert f"SANDBOX_HTTP_PROXY=http://{sn.GATEWAY}:{sn.PROXY_PORT}" in content
    assert f"SANDBOX_HTTPS_PROXY=http://{sn.GATEWAY}:{sn.PROXY_PORT}" in content
    lines = content.splitlines()
    assert f"HTTP_PROXY=http://{sn.GATEWAY}:{sn.PROXY_PORT}" not in lines
    assert f"HTTPS_PROXY=http://{sn.GATEWAY}:{sn.PROXY_PORT}" not in lines
    assert "169.254.169.254" in content
    no_proxy_lines = [
        line for line in lines if line.startswith("SANDBOX_NO_PROXY=")
    ]
    assert no_proxy_lines == [
        f"SANDBOX_NO_PROXY=127.0.0.1,localhost,169.254.169.254,{sn.LLM_GATEWAY_IP}"
    ]
    assert "*" not in no_proxy_lines[0]
    assert sn.SUBNET not in no_proxy_lines[0]
    assert "api.openai.com" not in content


def test_cleanup_removes_only_guard_rules(monkeypatch):
    iptables_calls = []
    docker_calls = []
    seen_checks = set()
    chain_deleted = False

    rules = [
        f"-A DOCKER-USER -j {sn.CHAIN}",
        "-A DOCKER-USER -j RETURN",
        f"-A INPUT -j {sn.CHAIN}",
        "-P INPUT ACCEPT",
    ]

    def iptables(*args, **kwargs):
        nonlocal chain_deleted
        iptables_calls.append(args)
        if args[0] == "-C":
            key = args[1]
            if key in seen_checks:
                return subprocess.CompletedProcess(args, 1)
            seen_checks.add(key)
            return subprocess.CompletedProcess(args, 0)
        if args[0] == "-S":
            remaining = (
                [rule for rule in rules if sn.CHAIN not in rule]
                if chain_deleted
                else rules
            )
            return subprocess.CompletedProcess(
                args, 0, stdout="\n".join(remaining)
            )
        if args[0] == "-X":
            chain_deleted = True
        return subprocess.CompletedProcess(args, 0)

    def docker(*args, **kwargs):
        docker_calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(sn, "_iptables", iptables)
    monkeypatch.setattr(sn, "run", docker)
    monkeypatch.setattr(sn, "_chain_exists", lambda: not chain_deleted)

    sn.cleanup()

    assert any(
        args[0] == "-D" and "DOCKER-USER" in args
        for args in iptables_calls
    )
    assert any(
        args[0] == "-D" and "INPUT" in args
        for args in iptables_calls
    )
    assert any(args[0] == "-X" for args in iptables_calls)
    assert any(
        args == ("-D", sn.CHAIN, *sn.gateway_firewall_rule())
        for args in iptables_calls
    )
    assert any(
        "network" in args[0] and "rm" in args[0]
        for args in docker_calls
    )


def test_generator_maps_and_restores_sandbox_proxy_env(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://original-host-proxy:8080")
    monkeypatch.setenv("SANDBOX_HTTP_PROXY", "http://172.28.0.1:3128")
    monkeypatch.setenv("SANDBOX_NO_PROXY", "127.0.0.1,localhost")

    values, originals = gt.take_sandbox_proxy_env()

    assert values["HTTP_PROXY"] == "http://172.28.0.1:3128"
    assert originals["HTTP_PROXY"] == "http://original-host-proxy:8080"
    assert "SANDBOX_HTTP_PROXY" not in os.environ
    assert "HTTP_PROXY" not in os.environ

    gt.expose_sandbox_proxy_env(values)
    assert os.environ["HTTP_PROXY"] == "http://172.28.0.1:3128"

    gt.restore_sandbox_proxy_env(originals)
    assert os.environ["HTTP_PROXY"] == "http://original-host-proxy:8080"
    assert "HTTPS_PROXY" not in os.environ


def test_generator_requires_explicit_sandbox_network():
    source = (
        Path(__file__).resolve().parents[1]
        / ".github/scripts/generate_tests.py"
    ).read_text(encoding="utf-8")
    assert "OH_SANDBOX_NETWORK is required" in source
    assert "network=sandbox_network" in source
    assert 'network="bridge"' not in source


def test_package_proxy_configuration_is_unchanged():
    assert sn.PROXY_PORT == 3128
    assert sn.GATEWAY == "172.28.0.1"
    assert "openai" not in proxy.DEFAULT_ALLOWLIST
    proxy_source = Path(proxy.__file__).read_text(encoding="utf-8")
    assert "api.openai.com" not in proxy_source


def test_allowed_host_is_exact_or_subdomain_only():
    allowlist = ("pypi.org", "files.pythonhosted.org")
    assert proxy.allowed_host("pypi.org", allowlist)
    assert proxy.allowed_host("FILES.PYTHONHOSTED.ORG", allowlist)
    assert not proxy.allowed_host("evilpypi.org", allowlist)
    assert not proxy.allowed_host("pypi.org.evil.test", allowlist)


def test_public_ip_check_rejects_internal_and_metadata_addresses():
    for address in (
        "127.0.0.1",
        "10.0.0.1",
        "172.17.0.1",
        "169.254.169.254",
        "192.168.1.1",
        "::1",
    ):
        assert not proxy.is_public_ip(address), address
    assert proxy.is_public_ip("151.101.0.223")


def test_is_public_ip_rejects_cgnat_and_non_global_ranges():
    for address in (
        "100.64.0.1",
        "192.0.0.1",
        "198.18.0.1",
        "169.254.169.254",
    ):
        assert not proxy.is_public_ip(address)
    assert proxy.is_public_ip("151.101.0.223")


def test_package_proxy_rejects_oversized_request_body(monkeypatch):
    handler = object.__new__(proxy.AllowlistProxyHandler)
    handler.path = "http://pypi.org/simple/"
    handler.headers = {"Content-Length": str(proxy.MAX_BODY_BYTES + 1)}
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()
    rejected = []
    handler._reject = lambda status="502 Bad Gateway": rejected.append(status)

    handler._handle_absolute("POST")

    assert any("413" in status for status in rejected)
    assert handler.rfile.tell() == 0


def test_package_proxy_limits_concurrent_connections(monkeypatch):
    server = object.__new__(proxy.ThreadingProxy)
    server._slots = proxy.threading.BoundedSemaphore(0)
    monkeypatch.setattr(
        proxy.threading,
        "Thread",
        lambda **kwargs: SimpleNamespace(start=lambda: None),
    )

    class Request:
        closed = False

        def close(self):
            self.closed = True

    request = Request()
    server.process_request(request, ("127.0.0.1", 12345))

    assert request.closed is True


def test_workflow_verifies_ipv6_isolation():
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github/workflows/openhands-test-generation.yml"
    ).read_text(encoding="utf-8")

    assert "/proc/net/if_inet6" in workflow
    assert "IPv6 address probe failed" in workflow
    assert "IPv6 egress probe failed" in workflow
    assert "sandbox_network.py --cleanup || true" not in workflow


def _cleanup_step_script():
    workflow = (
        Path(__file__).resolve().parents[1]
        / ".github/workflows/openhands-test-generation.yml"
    ).read_text(encoding="utf-8")
    step = workflow.split(
        "      - name: Cleanup isolated sandbox network\n", 1
    )[1]
    lines = step.splitlines()
    run_index = lines.index("        run: |")
    script_lines = []
    for line in lines[run_index + 1:]:
        if line.strip() and not line.startswith("          "):
            break
        script_lines.append(
            line[10:] if line.startswith("          ") else ""
        )
    return "\n".join(script_lines)


def test_workflow_cleanup_continues_after_firewall_failure(tmp_path):
    script = _cleanup_step_script()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"

    # The firewall cleanup fails, but every later cleanup step must still run.
    for name, exit_code in (
        ("python", 1),
        ("kill", 0),
        ("rm", 0),
        ("docker", 0),
    ):
        stub = bin_dir / name
        stub.write_text(
            "#!/bin/sh\n"
            f'printf "%s %s\\n" "{name}" "$*" >> "{log}"\n'
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

    (tmp_path / "package-proxy.pid").write_text("12345\n")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", "enable -n kill\n" + script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    commands = log.read_text(encoding="utf-8")
    assert (
        "python trusted/.github/scripts/sandbox_network.py --cleanup"
        in commands
    )
    assert "kill 12345" in commands
    assert "rm -f package-proxy.pid" in commands
    assert "docker rm -f oh-control-probe oh-target-probe" in commands
    assert result.returncode != 0
    assert "Cleanup failed for: sandbox firewall/network cleanup" in result.stdout


def test_resolve_container_id_supports_known_attributes():
    assert gt.resolve_container_id(SimpleNamespace(_container_id=" abc ")) == "abc"
    assert gt.resolve_container_id(SimpleNamespace(container_id="xyz")) == "xyz"


def test_resolve_container_id_fails_closed_when_missing():
    with pytest.raises(RuntimeError, match="container id is unavailable"):
        gt.resolve_container_id(SimpleNamespace())


def _start_proxy():
    server = proxy.ThreadingProxy(
        ("127.0.0.1", 0), proxy.AllowlistProxyHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def _proxy_request(port: int, raw: bytes) -> bytes:
    client = socket.create_connection(("127.0.0.1", port), timeout=3)
    client.sendall(raw)
    chunks = []
    while True:
        try:
            chunk = client.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        chunks.append(chunk)
    client.close()
    return b"".join(chunks)


def test_proxy_connect_rejects_disallowed_host():
    server, port = _start_proxy()
    try:
        response = _proxy_request(
            port,
            b"CONNECT evil.example:443 HTTP/1.1\r\n"
            b"Host: evil.example:443\r\n\r\n",
        )
        assert b"403" in response.splitlines()[0]
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_connect_rejects_private_resolved_ip(monkeypatch):
    monkeypatch.setattr(proxy, "resolve_public", lambda host: "127.0.0.1")
    server, port = _start_proxy()
    try:
        response = _proxy_request(
            port,
            b"CONNECT pypi.org:443 HTTP/1.1\r\n"
            b"Host: pypi.org:443\r\n\r\n",
        )
        assert b"403" in response.splitlines()[0]
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_get_forwards_allowed_absolute_request(monkeypatch):
    upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(1)
    upstream_address = upstream.getsockname()

    def serve_upstream():
        connection, _ = upstream.accept()
        connection.recv(65536)
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        )
        connection.close()
        upstream.close()

    threading.Thread(target=serve_upstream, daemon=True).start()
    monkeypatch.setattr(
        proxy.AllowlistProxyHandler,
        "_connect",
        lambda self, host, port: socket.create_connection(
            upstream_address, timeout=3
        ),
    )

    server, port = _start_proxy()
    try:
        response = _proxy_request(
            port,
            b"GET http://pypi.org/simple/ HTTP/1.1\r\n"
            b"Host: pypi.org\r\n\r\n",
        )
        assert b"200 OK" in response
        assert response.endswith(b"ok")
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_forwards_exactly_one_validated_host_header(monkeypatch):
    sent = []

    class FakeUpstream:
        def sendall(self, data):
            sent.append(data)

        def recv(self, size):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(
        proxy.AllowlistProxyHandler,
        "_connect",
        lambda self, host, port: FakeUpstream(),
    )

    handler = object.__new__(proxy.AllowlistProxyHandler)
    handler.path = "http://pypi.org/simple/"
    handler.headers = {"Host": "attacker.example", "X-Trace": "kept"}
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()

    handler._handle_absolute("GET")

    request = sent[0].decode()
    header_lines = [line for line in request.split("\r\n")[1:] if line]
    host_headers = [
        line for line in header_lines
        if line.lower().startswith("host:")
    ]
    assert host_headers == ["Host: pypi.org"]
    assert "attacker.example" not in request
    assert "X-Trace: kept" in header_lines


def test_proxy_rejects_oversized_request_over_real_socket():
    server, port = _start_proxy()
    try:
        request = (
            b"POST http://pypi.org/simple/ HTTP/1.1\r\n"
            b"Host: pypi.org\r\n"
            + f"Content-Length: {proxy.MAX_BODY_BYTES + 1}\r\n".encode()
            + b"\r\n"
        )
        response = _proxy_request(port, request)
        assert b"413" in response.splitlines()[0]
    finally:
        server.shutdown()
        server.server_close()


def test_resolve_public_rejects_any_private_answer(monkeypatch):
    public = (2, 1, 6, "", ("151.101.0.223", 0))

    monkeypatch.setattr(proxy.socket, "getaddrinfo", lambda *a, **k: [public])
    assert proxy.resolve_public("pypi.org") == "151.101.0.223"

    private = (2, 1, 6, "", ("10.0.0.5", 0))
    monkeypatch.setattr(
        proxy.socket,
        "getaddrinfo",
        lambda *a, **k: [public, private],
    )
    assert proxy.resolve_public("pypi.org") is None
