"""Codex through the perimeter: the Responses API door, wired like Claude Code's.

Same pipeline as ``test_gateway.py`` — identity, classification, rules, hold —
reached on ``POST /v1/responses`` and answered in OpenAI's shape. No network:
OpenAI is a mock transport that records what reaches it.
"""

from __future__ import annotations

import json

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from runner.audit.ledger import read_entries, verify_file
from runner.gateway_api import _canonical_responses, _response, gateway_router
from runner.kernel.types import Completion, ToolCall

CF = "RSSMRA80A01F205X"


def policy(*, local: str = "echo", key_env: str | None = "TEAM_KEY") -> dict:
    frontier = {
        "id": "frontier",
        "kind": "openai",
        "jurisdiction": "us",
        "max_class": "public",
        "quality": 95,
    }
    if key_env:
        frontier["api_key_env"] = key_env
    return {
        "version": 1,
        "default": "deny",
        "classes": {
            "restricted": {"patterns": [r"[A-Z]{6}\d{2}[A-Z]\d{2}[A-Z]\d{3}[A-Z]"]},
            "public": {"default": True},
        },
        "substrates": [
            {
                "id": "local-gpu",
                "kind": local,
                "jurisdiction": "on-prem",
                "max_class": "restricted",
            },
            frontier,
        ],
        "rules": [
            {"match": {"class": "restricted"}, "allow": ["local-gpu"], "on_unavailable": "hold"},
            {"match": {"class": "public"}, "allow": ["frontier"], "prefer": "quality"},
        ],
    }


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("ANNONA_HOME", str(tmp_path))
    monkeypatch.setenv("TEAM_KEY", "sk-team")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    sent: list[httpx.Request] = []

    def openai(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(
                b'event: response.created\ndata: {"type":"response.created","response":{}}\n\n'
                b'event: response.completed\ndata: {"type":"response.completed","response":'
                b'{"usage":{"input_tokens":900,"output_tokens":40,"total_tokens":940}}}\n\n'
            ),
        )

    def start(document: dict) -> TestClient:
        (tmp_path / "policy.yaml").write_text(yaml.safe_dump(document))
        app = FastAPI()
        app.include_router(gateway_router(transport=httpx.MockTransport(openai)))
        return TestClient(app, client=("127.0.0.1", 50000))

    start.sent = sent  # type: ignore[attr-defined]
    start.ledger = tmp_path / "ledger.jsonl"  # type: ignore[attr-defined]
    return start


def ask(text: str, **extra) -> dict:
    """What Codex sends: instructions, input items, tools, stream."""
    return {
        "model": "gpt-5-codex",
        "instructions": "You are Codex.",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
        ],
        "tools": [
            {
                "type": "function",
                "name": "shell",
                "description": "Run a command",
                "parameters": {"type": "object", "properties": {"command": {"type": "array"}}},
            },
            {"type": "custom", "name": "apply_patch", "description": "Edit files"},
        ],
        "stream": True,
        "store": False,
        **extra,
    }


def events(answer: httpx.Response) -> list[dict]:
    return [json.loads(line[6:]) for line in answer.text.splitlines() if line.startswith("data: ")]


def test_ordinary_code_reaches_openai_byte_for_byte_with_the_teams_key(gateway):
    client = gateway(policy())
    raw = json.dumps(ask("refactor this loop")).encode()

    answer = client.post(
        "/v1/responses",
        content=raw,
        headers={"authorization": "Bearer developer-key", "session_id": "c-1"},
    )

    assert answer.status_code == 200 and b"response.completed" in answer.content
    assert answer.headers["x-annona-substrate"] == "frontier"
    (request,) = gateway.sent
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.content == raw, "the request must cross unmodified"
    assert request.headers["authorization"] == "Bearer sk-team"
    assert request.headers["session_id"] == "c-1"
    usage = [e for e in read_entries(gateway.ledger) if e.kind == "usage"]
    assert usage[-1].detail["tokens_in"] == 900
    assert verify_file(gateway.ledger).ok


def test_without_a_key_of_its_own_the_developers_login_is_forwarded(gateway):
    client = gateway(policy(key_env=None))

    client.post("/v1/responses", json=ask("hi"), headers={"authorization": "Bearer dev-key"})

    (request,) = gateway.sent
    assert request.headers["authorization"] == "Bearer dev-key"


def test_a_company_identity_token_is_never_forwarded_to_openai(gateway, monkeypatch):
    document = policy(key_env=None)
    document["identity"] = {
        "required": False,
        "providers": [
            {
                "kind": "jwt",
                "issuer": "https://id.example",
                "audience": "annona",
                "jwks_url": "https://id.example/jwks",
            }
        ],
    }
    client = gateway(document)

    answer = client.post("/v1/responses", json=ask("hi"))

    assert gateway.sent == []
    assert answer.status_code == 400, answer.text


def test_a_tax_code_in_a_tool_output_is_answered_locally_and_never_sent(gateway):
    client = gateway(policy())
    body = ask("what is in the file?")
    body["input"] += [
        {"type": "function_call", "call_id": "c1", "name": "shell", "arguments": '{"command":[]}'},
        {"type": "function_call_output", "call_id": "c1", "output": f"cliente;{CF}"},
    ]

    answer = client.post("/v1/responses", json=body)

    assert answer.status_code == 200
    assert answer.headers["x-annona-substrate"] == "local-gpu"
    assert gateway.sent == []
    stream = events(answer)
    kinds = [e["type"] for e in stream]
    assert kinds[0] == "response.created" and kinds[-1] == "response.completed"
    assert "response.output_item.done" in kinds and "response.output_text.delta" in kinds
    done = stream[-1]["response"]
    assert done["status"] == "completed" and done["output"][0]["type"] == "message"


def test_with_the_local_model_gone_restricted_work_is_held_not_rerouted(gateway):
    client = gateway(policy(local="nonexistent-kind"))

    answer = client.post("/v1/responses", json=ask(f"codice fiscale {CF}"))

    assert answer.status_code == 400
    assert "held" in answer.json()["error"]["message"]
    assert gateway.sent == []


def test_a_codex_session_stays_restricted_once_it_has_seen_restricted_material(gateway):
    client = gateway(policy())
    session = {"session_id": "conv-1"}
    client.post("/v1/responses", json=ask(f"codice fiscale {CF}"), headers=session)

    same = client.post("/v1/responses", json=ask("summary of the above"), headers=session)
    by_cache_key = client.post(
        "/v1/responses", json=ask("summary", prompt_cache_key="conv-1"), headers={}
    )
    other = client.post("/v1/responses", json=ask("summary of the above"))

    assert same.headers["x-annona-substrate"] == "local-gpu"
    assert by_cache_key.headers["x-annona-substrate"] == "local-gpu"
    assert other.headers["x-annona-substrate"] == "frontier"


def test_an_unknown_caller_is_refused_in_openais_shape(gateway, monkeypatch):
    monkeypatch.setenv("ANNONA_PROXY_SECRET", "s3")
    document = policy()
    document["identity"] = {
        "required": True,
        "providers": [{"kind": "proxy", "secret_env": "ANNONA_PROXY_SECRET"}],
    }
    client = gateway(document)

    refused = client.post("/v1/responses", json=ask("hi"), headers={"x-forwarded-email": "a@x.it"})
    admitted = client.post(
        "/v1/responses",
        json=ask("hi"),
        headers={"x-forwarded-email": "dev@example.com", "x-annona-proxy-secret": "s3"},
    )

    assert refused.status_code == 401
    assert refused.json()["error"]["type"] == "authentication_error"
    assert admitted.status_code == 200
    (request,) = gateway.sent
    assert "x-forwarded-email" not in request.headers
    assert "x-annona-proxy-secret" not in request.headers


def test_codex_items_and_freeform_tools_survive_the_translation():
    body = ask("fix it")
    body["input"] += [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking"}]},
        {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": "*** Begin"},
        {"type": "custom_tool_call_output", "call_id": "p1", "output": "Done"},
        {"type": "message", "role": "developer", "content": "be brief"},
    ]

    request = _canonical_responses(body)

    assert "You are Codex." in request.system and "be brief" in request.system
    assert [t.name for t in request.tools] == ["shell", "apply_patch"]
    assert [turn.role for turn in request.transcript] == ["user", "assistant", "user"]
    call = request.transcript[1].blocks[-1]
    assert (call.name, call.arguments) == ("apply_patch", {"input": "*** Begin"})

    answer = _response(
        Completion(tool_calls=(ToolCall(id="x", name="apply_patch", arguments={"input": "P"}),)),
        "local",
        body,
    )
    assert answer["output"][0] | {"id": ""} == {
        "type": "custom_tool_call",
        "id": "",
        "call_id": "x",
        "name": "apply_patch",
        "input": "P",
        "status": "completed",
    }


def test_the_shipped_codex_policy_keeps_secrets_in_and_lets_code_out(gateway):
    """`examples/codex/policy.yaml` is what a team copies. It must do what it says."""
    from pathlib import Path

    document = yaml.safe_load(
        (Path(__file__).parent.parent / "examples/codex/policy.yaml").read_text()
    )
    document["substrates"][0] = {**document["substrates"][0], "kind": "echo", "probe": False}
    client = gateway(document)

    code = client.post("/v1/responses", json=ask("refactor src/main.py"))
    secret = client.post("/v1/responses", json=ask(f"cliente {CF}"))

    assert code.headers["x-annona-substrate"] == "openai"
    assert secret.headers["x-annona-substrate"] == "local-gpu"
    assert len(gateway.sent) == 1
