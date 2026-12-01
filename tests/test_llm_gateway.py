"""Tests for the trusted host-side LLM gateway (fake credentials only)."""

from __future__ import annotations

import inspect
import json
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import llm_gateway as gw  # noqa: E402

SENTINEL = "SENTINEL_UPSTREAM_KEY_NOT_REAL_1234"
WRONG_TOKEN = "WRONG_RUN_TOKEN_1234567890"
TOKEN = "DUMMY_RUN_TOKEN_1234567890"
MODEL = "gpt-5.4-mini"


class MockUpstream(BaseHTTPRequestHandler):
    """Local HTTPS stand-in for api.openai.com; never contacts the real API."""

    protocol_version = "HTTP/1.1"
    records: list[dict] = []
    mode = "ok"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def address_string(self) -> str:
        return "-"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        MockUpstream.records.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization", ""),
            "body": raw.decode("utf-8", "replace"),
        })
        if MockUpstream.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "https://127.0.0.1:1/v1/chat/completions")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = {
            "id": "mock-completion",
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "generated"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _make_cert(tmp_path: Path) -> tuple[str, str]:
    cert = tmp_path / "gateway-cert.pem"
    key = tmp_path / "gateway-key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return str(cert), str(key)


class Rig:
    """Start a mock HTTPS upstream and the HTTPS gateway under test."""

    def __init__(self, tmp_path: Path, **overrides) -> None:
        cert, key = _make_cert(tmp_path)
        MockUpstream.records = []
        MockUpstream.mode = "ok"
        self._threads: list[threading.Thread] = []
        self.upstream, thread = _serve(MockUpstream, cert, key)
        self._threads.append(thread)
        upstream_url = (
            f"https://127.0.0.1:{self.upstream.server_address[1]}{gw.CHAT_PATH}"
        )
        values = {
            "api_key": SENTINEL,
            "token": TOKEN,
            "model": MODEL,
            "cert_file": cert,
            "key_file": key,
            "host": "127.0.0.1",
            "port": 0,
            "upstream_url": upstream_url,
            "upstream_ca_file": cert,
        }
        values.update(overrides)
        self.config = gw.GatewayConfig(**values)
        self.gateway, thread = _serve(gw.make_handler(self.config), cert, key)
        self._threads.append(thread)
        self.url = f"https://127.0.0.1:{self.gateway.server_address[1]}"
        self.client_context = ssl._create_unverified_context()

    def __enter__(self) -> "Rig":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def close(self) -> None:
        for server in (self.gateway, self.upstream):
            server.shutdown()
            server.server_close()
        for thread in self._threads:
            thread.join(timeout=2)

    def post(
        self,
        body: dict | None = None,
        *,
        path: str = gw.CHAT_PATH,
        token: str | None = TOKEN,
        raw: bytes | None = None,
    ) -> tuple[int, bytes]:
        data = raw if raw is not None else json.dumps(body or {}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[gw.TOKEN_HEADER] = token
        request = urllib.request.Request(
            self.url + path, data=data, headers=headers, method="POST"
        )
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.client_context),
            urllib.request.ProxyHandler({}),
        )
        try:
            with opener.open(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()


def _serve(handler, cert: str, key: str) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def valid_body(**overrides) -> dict:
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}]}
    body.update(overrides)
    return body


def _message(body: bytes) -> str:
    try:
        return json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return ""


def test_valid_request_succeeds_with_only_sentinel_reaching_upstream(tmp_path):
    with Rig(tmp_path) as rig:
        status, body = rig.post(valid_body())
        assert status == 200
        assert json.loads(body)["choices"][0]["message"]["content"] == "generated"
        assert len(MockUpstream.records) == 1
        record = MockUpstream.records[0]
        assert record["path"] == gw.CHAT_PATH
        assert record["authorization"] == f"Bearer {SENTINEL}"
        assert SENTINEL not in body.decode("utf-8")
        assert json.loads(record["body"])["max_tokens"] <= rig.config.max_output_tokens


def test_missing_and_incorrect_tokens_are_rejected(tmp_path):
    with Rig(tmp_path) as rig:
        for token in (None, "", WRONG_TOKEN):
            status, body = rig.post(valid_body(), token=token)
            assert status == 401
            assert _message(body) == gw.ERR_AUTH
        assert MockUpstream.records == []


def test_wrong_model_and_invalid_paths_and_methods_are_rejected(tmp_path):
    with Rig(tmp_path) as rig:
        status, body = rig.post(valid_body(model="gpt-4o"))
        assert status == 400 and _message(body) == gw.ERR_MODEL
        status, body = rig.post(valid_body(), path="/v1/models")
        assert status == 404 and _message(body) == gw.ERR_PATH
        status, body = rig.post(valid_body(), path="/")
        assert status == 404
        request = urllib.request.Request(rig.url + gw.CHAT_PATH, method="GET")
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=rig.client_context),
            urllib.request.ProxyHandler({}),
        )
        try:
            with opener.open(request, timeout=5) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
        assert status == 405 and _message(body) == gw.ERR_METHOD
        assert MockUpstream.records == []


def test_oversized_request_is_rejected(tmp_path):
    with Rig(tmp_path, max_body_bytes=1024) as rig:
        raw = json.dumps(valid_body()).encode("utf-8")
        status, body = rig.post(raw=raw + b" " * 2000)
        assert status == 413 and _message(body) == gw.ERR_SIZE
        assert MockUpstream.records == []


def test_stream_true_and_unsupported_fields_are_rejected(tmp_path):
    with Rig(tmp_path) as rig:
        status, body = rig.post(valid_body(stream=True))
        assert status == 400 and _message(body) == gw.ERR_STREAM
        status, body = rig.post(valid_body(base_url="https://evil.invalid/v1"))
        assert status == 400 and _message(body) == gw.ERR_FIELDS
        status, body = rig.post(valid_body(api_base="https://evil.invalid/v1"))
        assert status == 400
        status, body = rig.post(valid_body(n=2))
        assert status == 400
        assert MockUpstream.records == []


def test_stream_false_is_accepted_and_stripped(tmp_path):
    with Rig(tmp_path) as rig:
        status, _ = rig.post(valid_body(stream=False))
        assert status == 200
        assert "stream" not in json.loads(MockUpstream.records[0]["body"])


def test_redirects_are_rejected_without_following(tmp_path):
    with Rig(tmp_path) as rig:
        MockUpstream.mode = "redirect"
        status, body = rig.post(valid_body())
        assert status == 502 and _message(body) == gw.ERR_UPSTREAM
        assert len(MockUpstream.records) == 1


def test_request_count_limit(tmp_path):
    with Rig(tmp_path, max_requests=1) as rig:
        assert rig.post(valid_body())[0] == 200
        status, body = rig.post(valid_body())
        assert status == 429 and _message(body) == gw.ERR_LIMIT
        assert len(MockUpstream.records) == 1


def test_rate_limit(tmp_path):
    with Rig(tmp_path, rate_per_minute=1) as rig:
        assert rig.post(valid_body())[0] == 200
        status, body = rig.post(valid_body())
        assert status == 429 and _message(body) == gw.ERR_LIMIT
        assert len(MockUpstream.records) == 1


def test_usage_limits(tmp_path):
    with Rig(tmp_path, max_total_tokens=5) as rig:
        status, body = rig.post(valid_body())
        assert status == 429 and _message(body) == gw.ERR_LIMIT
        assert MockUpstream.records == []
    with Rig(tmp_path, max_input_tokens=1) as rig:
        assert rig.post(valid_body())[0] == 429


def test_cost_budget_requires_prices_and_is_enforced(tmp_path):
    cert, key = _make_cert(tmp_path)
    unpriced = gw.GatewayConfig(
        api_key=SENTINEL,
        token=TOKEN,
        model=MODEL,
        cert_file=cert,
        key_file=key,
        max_cost_usd=1.0,
    )
    with pytest.raises(gw.GatewayConfigError):
        unpriced.validate()
    with Rig(
        tmp_path,
        max_cost_usd=0.001,
        input_cost_per_token=1.0,
        output_cost_per_token=1.0,
    ) as rig:
        status, body = rig.post(valid_body())
        assert status == 429 and _message(body) == gw.ERR_LIMIT


def test_expiration_is_enforced(tmp_path):
    with Rig(tmp_path) as rig:
        rig.config.expires_at = time.time() - 1
        status, body = rig.post(valid_body())
        assert status == 503 and _message(body) == gw.ERR_EXPIRED
        assert MockUpstream.records == []


def test_proxy_environment_cannot_redirect_upstream(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    with Rig(tmp_path) as rig:
        assert rig.post(valid_body())[0] == 200
        assert len(MockUpstream.records) == 1


def test_sentinel_never_appears_in_logs_or_errors(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    with Rig(tmp_path) as rig:
        bodies = []
        bodies.append(rig.post(valid_body(), token=WRONG_TOKEN)[1])
        bodies.append(rig.post(valid_body(model="other"))[1])
        MockUpstream.mode = "redirect"
        bodies.append(rig.post(valid_body())[1])
        bad = replace(
            rig.config,
            upstream_url="https://127.0.0.1:1/v1/chat/completions",
            timeout_seconds=1,
        )
        with pytest.raises(Exception) as exc_info:
            gw.call_upstream(bad, json.dumps(valid_body()).encode("utf-8"))
        text = "".join(part.decode("utf-8", "replace") for part in bodies)
        captured = capsys.readouterr()
        assert SENTINEL not in text
        assert SENTINEL not in str(exc_info.value)
        assert SENTINEL not in captured.out
        assert SENTINEL not in captured.err


def test_configuration_fails_closed(tmp_path):
    cert, key = _make_cert(tmp_path)
    base = {
        "api_key": SENTINEL,
        "token": TOKEN,
        "model": MODEL,
        "cert_file": cert,
        "key_file": key,
    }
    for field, value in (
        ("token", ""),
        ("token", "short"),
        ("model", ""),
        ("api_key", ""),
        ("cert_file", str(tmp_path / "missing.pem")),
        ("port", 70000),
        ("max_requests", 0),
        ("rate_per_minute", 0),
        ("max_body_bytes", 0),
        ("max_cost_usd", 1.0),
        ("expires_at", time.time() - 1),
    ):
        config = gw.GatewayConfig(**{**base, field: value})
        with pytest.raises(gw.GatewayConfigError) as exc_info:
            config.validate()
        assert SENTINEL not in str(exc_info.value)


def test_upstream_url_is_fixed():
    assert gw.UPSTREAM_URL == "https://api.openai.com/v1/chat/completions"
    main_source = inspect.getsource(gw.main)
    assert "UPSTREAM_URL" in main_source
    assert "LLM_UPSTREAM_BASE_URL" not in main_source
