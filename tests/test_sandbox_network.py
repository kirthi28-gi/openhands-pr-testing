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


def test_llm_build_uses_direct_openai() -> None:
    """Verify build_llm uses direct OpenAI API configuration."""
    import os
    original_key = os.getenv("OPENAI_API_KEY")
    try:
        os.environ["OPENAI_API_KEY"] = "sk-test-key-1234567890abcdef"
        os.environ["LLM_MODEL"] = "gpt-5.4-mini"
        llm = gt.build_llm()
        assert llm.model == "gpt-5.4-mini"
        assert llm.api_key.get_secret_value() == "sk-test-key-1234567890abcdef"
    finally:
        if original_key:
            os.environ["OPENAI_API_KEY"] = original_key
        else:
            os.environ.pop("OPENAI_API_KEY", None)


def test_llm_no_api_key_fails() -> None:
    """build_llm() should fail without OPENAI_API_KEY."""
    import os
    original_key = os.getenv("OPENAI_API_KEY")
    try:
        os.environ.pop("OPENAI_API_KEY", None)
        try:
            gt.build_llm()
            assert False, "Should have raised RuntimeError"
        except RuntimeError as e:
            assert "OPENAI_API_KEY environment variable is required" in str(e)
    finally:
        if original_key:
            os.environ["OPENAI_API_KEY"] = original_key
        else:
            os.environ.pop("OPENAI_API_KEY", None)


def test_untrusted_forward_env_no_credentials():
    """Verify that UNTRUSTED_FORWARD_ENV does not contain real credentials."""
    assert "LLM_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OPENAI_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "SSL_CERT_FILE" in gt.UNTRUSTED_FORWARD_ENV


def test_untrusted_forward_env_contains_session_keys():
    """Session keys are no longer automatically forwarded."""
    assert "SESSION_API_KEY" not in gt.UNTRUSTED_FORWARD_ENV
    assert "OH_SESSION_API_KEYS_0" not in gt.UNTRUSTED_FORWARD_ENV
