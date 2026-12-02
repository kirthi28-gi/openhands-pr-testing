"""Phase 3 integration checks for trusted gateway wiring (dummy values only)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

DUMMY_TOKEN = "DUMMY_GATEWAY_TOKEN_1234567890"
SENTINEL = "SENTINEL_REAL_KEY_MUST_NOT_LEAK"
EXPECTED_URL = "https://172.28.0.1:4318/v1"

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import generate_tests as gt  # noqa: E402
