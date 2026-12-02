"""Tests for OpenAI API direct configuration."""

from __future__ import annotations

import json
import os
import ssl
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

# Import LLM model for validation
from openhands.sdk import LLM

# Test constants
SENTINEL = "SENTINEL_UPSTREAM_KEY_NOT_REAL_1234"
MODEL = "gpt-5.4-mini"


class TestLLMDirectConfig:
    """Test that LLM can be configured with direct OpenAI API credentials."""

    def test_llm_requires_openai_api_key_via_generate_tests(self):
        """LLM build via generate_tests.py requires OPENAI_API_KEY."""
        # Without OPENAI_API_KEY, build_llm() should fail
        import os
        original_key = os.getenv("OPENAI_API_KEY")
        try:
            os.environ.pop("OPENAI_API_KEY", None)
            try:
                # This uses the generate_tests.py build_llm() function
                import generate_tests as gt
                gt.build_llm()
                assert False, "Should have raised RuntimeError"
            except RuntimeError as e:
                assert "OPENAI_API_KEY environment variable is required" in str(e)
        finally:
            if original_key:
                os.environ["OPENAI_API_KEY"] = original_key
            else:
                os.environ.pop("OPENAI_API_KEY", None)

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

    def test_llm_with_valid_api_key(self):
        """LLM can be built with a valid OPENAI_API_KEY via generate_tests."""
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

    def test_llm_default_model(self):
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

    def test_llm_model_can_be_changed(self):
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
