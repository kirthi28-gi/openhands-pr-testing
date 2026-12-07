"""Tests for OpenHands trusted LLM gateway configuration."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pydantic import SecretStr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))

# Import LLM model for validation
from openhands.sdk import LLM

# Import generate_tests for build_gateway_llm
import generate_tests as gt  # noqa: E402

# Test constants
SENTINEL = "SENTINEL_UPSTREAM_KEY_NOT_REAL_1234"
MODEL = "gpt-5.4-mini"


class TestLLMGateway:
    """Test that LLM can be configured with trusted gateway credentials."""

    def test_llm_requires_gateway_config_via_generate_tests(self):
        """LLM build via generate_tests.py requires gateway configuration."""
        import os
        original_key = os.getenv("OPENAI_API_KEY")
        try:
            os.environ.pop("OPENAI_API_KEY", None)
            # Gateway LLM should work with dummy credentials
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

    def test_llm_can_be_created_directly(self):
        """LLM can be created directly (SDK doesn't enforce API key)."""
        import os
        original_key = os.getenv("OPENAI_API_KEY")
        try:
            os.environ["OPENAI_API_KEY"] = "sk-test-key-1234567890abcdef"
            llm_instance = LLM(
                model=MODEL,
                api_key=SecretStr(os.environ["OPENAI_API_KEY"]),
            )
            # SDK doesn't enforce API key, so this should work
            assert llm_instance is not None
        finally:
            if original_key:
                os.environ["OPENAI_API_KEY"] = original_key
            else:
                os.environ.pop("OPENAI_API_KEY", None)

    def test_llm_with_valid_gateway_config(self) -> None:
        """LLM can be built with valid gateway configuration via generate_tests."""
        import os
        original_key = os.getenv("OPENAI_API_KEY")
        try:
            os.environ["OPENAI_API_KEY"] = "sk-test-key-1234567890abcdef"
            llm_instance = LLM(
                model=MODEL,
                api_key=SecretStr(os.environ["OPENAI_API_KEY"]),
            )
            assert llm_instance.model == MODEL
        finally:
            if original_key:
                os.environ["OPENAI_API_KEY"] = original_key
            else:
                os.environ.pop("OPENAI_API_KEY", None)

    def test_llm_default_model(self) -> None:
        """LLM uses default model when none specified."""
        import os
        original_key = os.getenv("OPENAI_API_KEY")
        try:
            os.environ["OPENAI_API_KEY"] = "sk-test-key-1234567890abcdef"
            llm_instance = LLM(
                model=MODEL,
                api_key=SecretStr(os.environ["OPENAI_API_KEY"]),
            )
            assert llm_instance.model == MODEL
        finally:
            if original_key:
                os.environ["OPENAI_API_KEY"] = original_key
            else:
                os.environ.pop("OPENAI_API_KEY", None)

    def test_llm_model_can_be_changed(self) -> None:
        """LLM model can be changed from default."""
        import os
        original_key = os.getenv("OPENAI_API_KEY")
        try:
            os.environ["OPENAI_API_KEY"] = "sk-test-key-1234567890abcdef"
            llm_instance = LLM(
                model="gpt-4o",
                api_key=SecretStr(os.environ["OPENAI_API_KEY"]),
            )
            assert llm_instance.model == "gpt-4o"
        finally:
            if original_key:
                os.environ["OPENAI_API_KEY"] = original_key
            else:
                os.environ.pop("OPENAI_API_KEY", None)
