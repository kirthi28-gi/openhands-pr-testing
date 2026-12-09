"""Tests for OpenHands PR testing sandbox environment (gateway architecture).

The sandbox uses a trusted LLM gateway with certificate-based authentication.
Session keys are NOT forwarded to the untrusted sandbox.
"""

from __future__ import annotations

import subprocess
import tempfile
import json
import os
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


def test_llm_build_uses_gateway() -> None:
    """Verify build_gateway_llm uses the trusted LLM gateway."""
    import os
    original_key = os.getenv("OPENAI_API_KEY")
    try:
        os.environ.pop("OPENAI_API_KEY", None)
        # Use dummy gateway credentials
        os.environ["OH_LLM_GATEWAY_URL"] = "https://172.28.0.1:4318/v1"
        os.environ["OH_LLM_GATEWAY_TOKEN"] = "dummy-token"
        os.environ["OH_LLM_GATEWAY_CA_FILE"] = "/tmp/test-ca.pem"
        # Create a dummy CA file for the test
        import pathlib
        pathlib.Path("/tmp/test-ca.pem").write_text("")
        llm = gt.build_gateway_llm()
        assert llm.model == "gpt-5.4-mini"
        # Gateway LLM uses dummy key, not real OPENAI_API_KEY
        assert llm.api_key.get_secret_value() == "not-a-secret"
    finally:
        if original_key:
            os.environ["OPENAI_API_KEY"] = original_key
        else:
            os.environ.pop("OPENAI_API_KEY", None)
        # Clean up
        os.environ.pop("OH_LLM_GATEWAY_URL", None)
        os.environ.pop("OH_LLM_GATEWAY_TOKEN", None)
        os.environ.pop("OH_LLM_GATEWAY_CA_FILE", None)


def test_llm_no_gateway_config_fails() -> None:
    """build_gateway_llm() should fail without proper gateway configuration."""
    import os
    original_llm_gateway_url = os.getenv("OH_LLM_GATEWAY_URL")
    try:
        os.environ.pop("OH_LLM_GATEWAY_URL", None)
        os.environ.pop("OH_LLM_GATEWAY_TOKEN", None)
        os.environ.pop("OH_LLM_GATEWAY_CA_FILE", None)
        try:
            gt.build_gateway_llm()
            assert False, "Should have raised RuntimeError"
        except RuntimeError as e:
            assert "Trusted LLM gateway configuration is unavailable" in str(e)
    finally:
        if original_llm_gateway_url:
            os.environ["OH_LLM_GATEWAY_URL"] = original_llm_gateway_url


def test_untrusted_forward_env_no_credentials() -> None:
    """Verify that UNTRUSTED_FORWARD_ENV does not contain real credentials."""
    assert "LLM_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OPENAI_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "SSL_CERT_FILE" in gt.UNTRUSTED_FORWARD_ENV


def test_untrusted_forward_env_no_session_keys() -> None:
    """Session keys are NOT forwarded to the untrusted sandbox."""
    assert "SESSION_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OH_SESSION_API_KEYS_0" not in gt.UNTRUSTED_FORWARD_ENV

def test_session_key_generated_and_forwarded() -> None:
    """Verify that a session key is generated and forwarded to the agent-server."""
    import secrets
