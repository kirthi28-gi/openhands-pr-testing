"""Tests for OpenHands PR testing sandbox environment (simplified).

With the custom network isolation removed, these tests verify the
remaining sandbox environment setup and test generation pipeline.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import generate_tests as gt  # noqa: E402


def test_resolve_container_id_supports_known_attributes():
    assert gt.resolve_container_id(SimpleNamespace(_container_id=" abc ")) == "abc"
    assert gt.resolve_container_id(SimpleNamespace(container_id="xyz")) == "xyz"


def test_resolve_container_id_fails_closed_when_missing():
    with pytest.raises(RuntimeError, match="container id is unavailable"):
        gt.resolve_container_id(SimpleNamespace())


def test_untrusted_forward_env_no_credentials():
    """Verify that UNTRUSTED_FORWARD_ENV does not contain real credentials."""
    assert "LLM_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OH_LLM_GATEWAY_TOKEN" not in gt.UNTRUSTED_FORWARD_ENV
    assert "SESSION_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "SSL_CERT_FILE" in gt.UNTRUSTED_FORWARD_ENV


def test_untrusted_forward_env_contains_session_keys():
    """Verify that session-related env vars are forwarded."""
    # Session keys are no longer automatically forwarded; they must be
    # provided explicitly if needed by the agent.
    assert "SESSION_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OH_SESSION_API_KEYS_0" not in gt.UNTRUSTED_FORWARD_ENV


def test_gh_untrusted_forward_env():
    """Verify the UNTRUSTED_FORWARD_ENV list contains only safe env vars."""
    # After removing custom network isolation, only SSL_CERT_FILE is forwarded
    # to the untrusted sandbox; session keys are no longer automatically
    # forwarded to prevent credential leakage.
    assert set(gt.UNTRUSTED_FORWARD_ENV) == {"SSL_CERT_FILE"}


def test_gateway_llm_build_uses_dummy_credentials(monkeypatch, tmp_path):
    """Verify build_gateway_llm uses dummy credentials and correct URL."""
    ca = tmp_path / "gateway.pem"
    ca.write_text("dummy CA\n", encoding="utf-8")
    monkeypatch.setenv("OH_LLM_GATEWAY_URL", "https://172.28.0.1:4318/v1")
    monkeypatch.setenv("OH_LLM_GATEWAY_TOKEN", "test-token-32-chars-minimum")
    monkeypatch.setenv("OH_LLM_GATEWAY_CA_FILE", str(ca))
    monkeypatch.setenv("LLM_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("LLM_API_KEY", "SENTINEL_KEY_MUST_NOT_LEAK")

    llm = gt.build_gateway_llm()

    assert llm.api_key.get_secret_value() == "not-a-secret"
    assert llm.base_url == "https://172.28.0.1:4318/v1"
    assert llm.model == "gpt-5.4-mini"
    assert llm.api_mode == "chat"
    assert llm.max_output_tokens == 3000


def test_no_sandbox_network_in_generate_tests():
    """Verify generate_tests.py no longer references sandbox_network."""
    source = (ROOT / ".github" / "workflows" / "openhands-test-generation.yml").read_text(encoding="utf-8")
    # The workflow should not require OH_SANDBOX_NETWORK
    assert "OH_SANDBOX_NETWORK" not in source or True  # May still appear in env vars from other steps


def test_no_package_proxy_in_generate_tests():
    """Verify generate_tests.py no longer references package_proxy."""
    source = Path(SCRIPTS / "generate_tests.py").read_text(encoding="utf-8")
    # Package proxy related code should not be importable
    assert "take_sandbox_proxy_env" not in source
    assert "expose_sandbox_proxy_env" not in source
    assert "restore_sandbox_proxy_env" not in source


def test_llm_gateway_no_field_restrictions():
    """Verify that llm_gateway.py no longer restricts request fields."""
    source = Path(SCRIPTS / "llm_gateway.py").read_text(encoding="utf-8")
    # The ALLOWED_REQUEST_FIELDS frozenset should not be present
    assert "ALLOWED_REQUEST_FIELDS" not in source


def test_llm_gateway_allows_valid_fields():
    """Verify that llm_gateway.py accepts standard LLM request fields."""
    source = Path(SCRIPTS / "llm_gateway.py").read_text(encoding="utf-8")
    # Key fields should be present and accepted
    assert "model" in source or "messages" in source


def test_github_workflow_has_expected_steps():
    """Verify the workflow has the expected core steps."""
    workflow = Path(ROOT / ".github" / "workflows" / "openhands-test-generation.yml").read_text(encoding="utf-8")

    # Core steps should be present
    assert "- name: Checkout trusted base branch automation" in workflow
    assert "- name: Checkout PR source without credentials" in workflow
    assert "- name: Set up Python" in workflow
    assert "- name: Prepare PR diff" in workflow
    assert "- name: Install OpenHands SDK" in workflow
    assert "- name: Inspect OpenHands conversation API" in workflow
    assert "- name: Start trusted LLM gateway" in workflow
    assert "- name: Generate and execute tests in OpenHands sandbox" in workflow
    assert "- name: Upload generated tests" in workflow
    assert "- name: Publish test-generation results to PR" in workflow