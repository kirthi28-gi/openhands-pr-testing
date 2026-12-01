"""Phase 3 integration checks for trusted gateway wiring (dummy values only)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import generate_tests as gt  # noqa: E402
import sandbox_network as sn  # noqa: E402

DUMMY_TOKEN = "DUMMY_GATEWAY_TOKEN_1234567890"
SENTINEL = "SENTINEL_REAL_KEY_MUST_NOT_LEAK"
EXPECTED_URL = f"https://{sn.LLM_GATEWAY_IP}:{sn.LLM_GATEWAY_PORT}/v1"
WORKFLOW = ROOT / ".github" / "workflows" / "openhands-test-generation.yml"


def _step(name: str) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    marker = f"      - name: {name}\n"
    assert marker in text
    remainder = text.split(marker, 1)[1]
    next_step = remainder.find("\n      - name: ")
    return remainder if next_step == -1 else remainder[:next_step]


def test_build_gateway_llm_uses_only_dummy_credentials(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy CA material\n", encoding="utf-8")
    monkeypatch.setenv("OH_LLM_GATEWAY_URL", EXPECTED_URL)
    monkeypatch.setenv("OH_LLM_GATEWAY_TOKEN", DUMMY_TOKEN)
    monkeypatch.setenv("OH_LLM_GATEWAY_CA_FILE", str(ca))
    monkeypatch.setenv("LLM_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("LLM_API_KEY", SENTINEL)

    llm = gt.build_gateway_llm()

    assert llm.api_key.get_secret_value() == "not-a-secret"
    assert llm.base_url == EXPECTED_URL
    assert llm.extra_headers == {"X-Gateway-Auth": DUMMY_TOKEN}
    assert llm.api_mode == "chat"
    assert llm.model == "gpt-5.4-mini"
    assert llm.num_retries == 0
    assert llm.max_output_tokens == 3000
    assert llm.reasoning_effort == "none"

    dumped = llm.model_dump(mode="json", context={"expose_secrets": True})
    assert SENTINEL not in json.dumps(dumped)
    assert dumped["api_key"] == "not-a-secret"
    assert dumped["api_mode"] == "chat"
    assert dumped["extra_headers"]["X-Gateway-Auth"] == DUMMY_TOKEN


def test_build_gateway_llm_fails_closed(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy CA material\n", encoding="utf-8")
    monkeypatch.setenv("OH_LLM_GATEWAY_URL", EXPECTED_URL)
    monkeypatch.setenv("OH_LLM_GATEWAY_TOKEN", DUMMY_TOKEN)
    monkeypatch.setenv("OH_LLM_GATEWAY_CA_FILE", str(ca))

    monkeypatch.setenv("OH_LLM_GATEWAY_URL", "https://evil.invalid:4318/v1")
    with pytest.raises(RuntimeError, match="gateway configuration"):
        gt.build_gateway_llm()

    monkeypatch.setenv("OH_LLM_GATEWAY_URL", EXPECTED_URL)
    monkeypatch.delenv("OH_LLM_GATEWAY_TOKEN")
    with pytest.raises(RuntimeError, match="gateway configuration"):
        gt.build_gateway_llm()

    monkeypatch.setenv("OH_LLM_GATEWAY_TOKEN", DUMMY_TOKEN)
    monkeypatch.setenv("OH_LLM_GATEWAY_CA_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(RuntimeError, match="gateway configuration"):
        gt.build_gateway_llm()


def test_generator_source_never_reads_real_key():
    source = (SCRIPTS / "generate_tests.py").read_text(encoding="utf-8")
    assert "LLM_API_KEY" not in source
    assert "LLM_BASE_URL" not in source
    assert 'api_mode="chat"' in source
    assert "OH_LLM_GATEWAY_URL" in source
    assert "OH_LLM_GATEWAY_TOKEN" in source
    assert "X-Gateway-Auth" in source
    assert "GATEWAY_CA_CONTAINER_PATH" in source


def test_forward_env_contains_no_gateway_credentials():
    assert "LLM_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OH_LLM_GATEWAY_TOKEN" not in gt.UNTRUSTED_FORWARD_ENV
    assert "SSL_CERT_FILE" in gt.UNTRUSTED_FORWARD_ENV
    assert "SESSION_API_KEY" in gt.UNTRUSTED_FORWARD_ENV
    assert "HTTP_PROXY" in gt.UNTRUSTED_FORWARD_ENV
    assert gt.GATEWAY_CA_CONTAINER_PATH.startswith("/workspace/")


def test_workflow_gateway_step_is_secret_scoped():
    step = _step("Start trusted LLM gateway")
    assert "LLM_API_KEY: ${{ secrets.LLM_API_KEY }}" in step
    assert "openssl rand -hex 32" in step
    assert '>> "$GITHUB_ENV"' in step
    assert 'export LLM_GATEWAY_TOKEN="$gateway_token"' in step
    assert "nohup python trusted/.github/scripts/llm_gateway.py" in step
    assert "echo $! > gateway.pid" in step
    assert "chmod 600 \"$gateway_dir/gateway.key\"" in step
    assert "-addext \"subjectAltName=IP:172.28.0.1\"" in step
    assert "--cacert" in step and "401" in step
    assert 'echo "$gateway_token"' not in step


def test_workflow_generation_step_has_no_real_key():
    step = _step("Generate and execute tests in OpenHands sandbox")
    assert "LLM_API_KEY" not in step
    assert "LLM_BASE_URL" not in step
    assert "OH_LLM_GATEWAY_URL: https://172.28.0.1:4318/v1" in step
    assert "OH_LLM_GATEWAY_TOKEN: ${{ env.OH_LLM_GATEWAY_TOKEN }}" in step
    assert "OH_LLM_GATEWAY_CA_FILE:" in step
    assert "LLM_MODEL: gpt-5.4-mini" in step


def test_workflow_verifies_gateway_and_blocks_openai():
    step = _step("Verify sandbox network isolation")
    assert '("172.28.0.1",4318)' in step
    assert "gateway-connectivity probe failed" in step
    assert "https://api.openai.com/v1/models" in step
    assert "direct-openai-via-proxy probe failed" in step
    assert "package-proxy probe failed" in step
    assert "metadata probe failed" in step


def test_workflow_cleanup_stops_gateway_and_removes_key_material():
    step = _step("Cleanup isolated sandbox network")
    assert "gateway.pid" in step
    assert "trusted LLM gateway shutdown" in step
    assert 'rm -rf "$RUNNER_TEMP/oh-llm-gateway"' in step
    assert "gateway credential cleanup" in step


def test_workflow_order_is_network_gateway_verify_generate():
    text = WORKFLOW.read_text(encoding="utf-8")
    names = [
        "Configure isolated sandbox network",
        "Start trusted LLM gateway",
        "Verify sandbox network isolation",
        "Generate and execute tests in OpenHands sandbox",
    ]
    positions = [text.index(f"- name: {name}") for name in names]
    assert positions == sorted(positions)
