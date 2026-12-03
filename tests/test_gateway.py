"""Claude Code through the perimeter: what crosses, what stays, what stops.

The gateway adds no decision of its own — these check that the door is wired to
the same perimeter as everything else, and that the one new thing it does
(forwarding bytes verbatim) cannot be used to carry what a rule kept in.
"""

from __future__ import annotations

import json

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from runner.audit.ledger import verify_file
from runner.gateway_api import gateway_router

CF = "RSSMRA85T10A562S"


def policy(*, local: str = "echo", on_unavailable: str = "hold") -> dict:
    return {
        "version": 1,
        "default": "deny",
        "classes": {
            "restricted": {"patterns": [r"[A-Z]{6}\d{2}[A-Z]\d{2}[A-Z]\d{3}[A-Z]"]},
            "internal": {},
            "public": {"default": True},
        },
        "substrates": [
            {
                "id": "local-gpu",
                "kind": local,
                "jurisdiction": "on-prem",
                "max_class": "restricted",
            },
            {
                "id": "frontier",
                "kind": "anthropic",
                "api_key_env": "TEAM_KEY",
                "jurisdiction": "us",
                "max_class": "public",
                "quality": 98,
            },
        ],
        "rules": [
            {
                "match": {"class": "restricted"},
                "allow": ["local-gpu"],
                "on_unavailable": on_unavailable,
            },
            {"match": {"class": "internal"}, "allow": ["local-gpu"], "on_unavailable": "hold"},
            {"match": {"class": "public"}, "allow": ["frontier"], "prefer": "quality"},
        ],
    }


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """A daemon with a policy, and an Anthropic that records what reaches it."""
    monkeypatch.setenv("ANNONA_HOME", str(tmp_path))
    monkeypatch.setenv("TEAM_KEY", "sk-team")
    sent: list[httpx.Request] = []

    def anthropic(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(
                b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
                b'{"input_tokens":12,"cache_read_input_tokens":900,"output_tokens":1}}}\n\n'
                b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":40}}\n\n'
                b"event: message_stop\ndata: {}\n\n"
            ),
        )

    def start(document: dict) -> TestClient:
        (tmp_path / "policy.yaml").write_text(yaml.safe_dump(document))
        app = FastAPI()
        app.include_router(gateway_router(transport=httpx.MockTransport(anthropic)))
        return TestClient(app, client=("127.0.0.1", 50000))

    start.sent = sent  # type: ignore[attr-defined]
    start.ledger = tmp_path / "ledger.jsonl"  # type: ignore[attr-defined]
    return start


def ask(text: str, **extra) -> dict:
    return {
        "model": "claude-opus-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": text}],
        **extra,
    }


def test_ordinary_code_reaches_claude_byte_for_byte_with_the_teams_key(gateway):
    client = gateway(policy())
    raw = json.dumps(ask("refactor this loop", stream=True, thinking={"type": "adaptive"})).encode()

    answer = client.post(
        "/v1/messages?beta=true",
        content=raw,
        headers={"authorization": "Bearer developer-token", "anthropic-beta": "x-1"},
    )

    assert answer.status_code == 200 and b"message_stop" in answer.content
    assert answer.headers["x-annona-substrate"] == "frontier"
    (request,) = gateway.sent
    assert request.content == raw, "the request must cross unmodified, or caching breaks"
    assert request.url.params["beta"] == "true"
    assert request.headers["anthropic-beta"] == "x-1"
    assert request.headers["x-api-key"] == "sk-team"
    assert "authorization" not in request.headers
    assert verify_file(gateway.ledger).ok


def test_a_tax_code_in_a_tool_result_is_answered_locally_and_never_sent(gateway):
    client = gateway(policy())
    body = ask("what is in the file?", stream=True)
    body["messages"] += [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.csv"}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": f"cliente;{CF}"}],
        },
    ]

    answer = client.post("/v1/messages", json=body)

    assert answer.status_code == 200
    assert answer.headers["x-annona-substrate"] == "local-gpu"
    assert gateway.sent == []
    events = [line[7:] for line in answer.text.splitlines() if line.startswith("event: ")]
    assert events[0] == "message_start" and events[-1] == "message_stop"
    assert "content_block_delta" in events


def test_with_the_local_model_gone_restricted_work_is_held_not_rerouted(gateway):
    client = gateway(policy(local="nonexistent-kind"))

    answer = client.post("/v1/messages", json=ask(f"codice fiscale {CF}"))

    assert answer.status_code == 400
    assert answer.json()["error"]["type"] == "invalid_request_error"
    assert "held" in answer.json()["error"]["message"]
    assert gateway.sent == []


def test_a_session_stays_restricted_after_its_transcript_was_compacted(gateway):
    client = gateway(policy())
    session = {"x-claude-code-session-id": "s-1"}
    client.post("/v1/messages", json=ask(f"codice fiscale {CF}"), headers=session)

    same = client.post("/v1/messages", json=ask("summary of the above"), headers=session)
    other = client.post("/v1/messages", json=ask("summary of the above"))

    assert same.headers["x-annona-substrate"] == "local-gpu"
    assert other.headers["x-annona-substrate"] == "frontier"
    assert len(gateway.sent) == 1
    assert verify_file(gateway.ledger).ok


def test_a_redacted_request_never_goes_out_as_the_original_bytes(gateway, monkeypatch):
    """Redaction lets a lowered copy cross. The passthrough must not undo it."""
    from runner.kernel.errors import ConfigurationError
    from runner.kernel.types import Capabilities, Completion
    from runner.policy.redaction import Redaction

    class Redactor:
        name = "test"

        def analyse(self, text: str) -> Redaction:
            return Redaction(
                text=text.replace(CF, "<CF_1>"),
                mapping={"<CF_1>": CF} if CF in text else {},
                labels={"CODICE_FISCALE": 1} if CF in text else {},
            )

    class Translated:
        seen: list[str] = []
        capabilities = Capabilities(context_window=200_000)

        def complete(self, request):
            self.seen.append(str(request.transcript[-1].blocks[-1].content))
            return Completion(text_parts=("ok <CF_1>",))

    document = policy(local="nonexistent-kind", on_unavailable="redact")
    document["egress"] = {"redact": {"allowed_for": ["restricted"]}}
    document["redaction"] = {"provider": "rizzo-pii", "endpoint": "http://x", "floor": "public"}
    monkeypatch.setattr("runner.services.enforcement.build_redactor", lambda _policy: Redactor())

    def build(substrate):
        if substrate.id != "frontier":
            raise ConfigurationError("the local model is not installed")
        return Translated()

    monkeypatch.setattr("runner.gateway_api.build_backend", build)
    client = gateway(document)

    answer = client.post("/v1/messages", json=ask(f"scrivi a {CF}"))

    assert answer.status_code == 200, answer.text
    assert gateway.sent == [], "the original bytes carry the identifier"
    assert Translated.seen and CF not in Translated.seen[0]
    assert CF in answer.json()["content"][0]["text"], "re-identified here, on the way back"


def test_the_shipped_team_policy_keeps_secrets_in_and_lets_code_out(gateway):
    """`examples/claude-code/policy.yaml` is what a team copies. It must do what it says."""
    from pathlib import Path

    document = yaml.safe_load(
        (Path(__file__).parent.parent / "examples/claude-code/policy.yaml").read_text()
    )
    document["substrates"][0] = {**document["substrates"][0], "kind": "echo", "probe": False}
    client = gateway(document)

    def read(path: str) -> dict:
        body = ask("open it")
        body["messages"].append(
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": path}}
                ],
            }
        )
        return body

    code = client.post("/v1/messages", json=read("/Users/anna/dev/app/src/main.py"))
    env = client.post("/v1/messages", json=read("/Users/anna/dev/app/.env.production"))
    matter = client.post("/v1/messages", json=read("/srv/lavori/clienti/rossi/contratto.md"))

    assert code.headers["x-annona-substrate"] == "claude"
    assert env.headers["x-annona-substrate"] == "local-gpu"
    assert matter.headers["x-annona-substrate"] == "local-gpu"


def test_the_company_key_is_not_lent_to_an_anonymous_caller_from_the_network(gateway):
    client = gateway(policy())
    client.__init__(client.app, client=("10.0.0.7", 50000))

    answer = client.post("/v1/messages", json=ask("refactor this loop"))

    assert answer.status_code == 400
    assert gateway.sent == []


def test_a_small_model_is_shown_the_conversation_not_claude_codes_manual():
    """Claude Code writes for 200k tokens. A 32k model must still see the question."""
    from runner.gateway_api import LOCAL_TOOLS, _canonical, _fit, _size

    schema = {"type": "object", "properties": {"x": {"type": "string", "description": "y" * 2000}}}
    names = [
        "Read",
        "Bash",
        "Agent",
        "Workflow",
        "WebSearch",
        *[f"mcp__tool_{i}" for i in range(40)],
    ]
    body = ask("first question")
    body["system"] = "manual " * 4000 + "\n - Primary working directory: /srv/lavoro\n"
    body["tools"] = [
        {"name": n, "description": "long\n\n" + "d" * 3000, "input_schema": schema} for n in names
    ]
    body["messages"] += [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "r" * 9000}],
        },
        {"role": "assistant", "content": "an old answer"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "reminder " * 2000},
                {"type": "text", "text": "what is in nota.txt?"},
            ],
        },
    ]
    body["messages"].append({"role": "system", "content": "harness " * 5000})
    whole = _canonical(body)
    assert _size(whole) > 32_768

    fitted = _fit(whole, 8_192)

    assert _size(fitted) <= 8_192
    assert {t.name for t in fitted.tools} == {"Read", "Bash"} <= set(LOCAL_TOOLS)
    assert fitted.transcript[-1].blocks[-1].content == "what is in nota.txt?"
    assert fitted.transcript[0].role == "user"
    assert "/srv/lavoro" in fitted.system, "a file tool needs to know where it is"
    assert _fit(whole, 400_000).tools == whole.tools, "a model that can read it all is shown it all"


def test_the_team_report_says_who_sent_what_where_and_what_it_cost(gateway, monkeypatch):
    """The Friday question, answered from the ledger alone."""
    from runner.audit.ledger import read_entries
    from runner.audit.report import render_html, team_report

    monkeypatch.setenv("ANNONA_PROXY_SECRET", "s3")
    document = policy()
    document["identity"] = {
        "required": True,
        "providers": [{"kind": "proxy", "secret_env": "ANNONA_PROXY_SECRET"}],
    }
    client = gateway(document)

    def as_(email: str) -> dict:
        return {"x-forwarded-email": email, "x-annona-proxy-secret": "s3"}

    client.post("/v1/messages", json=ask("refactor"), headers=as_("matteo@akaion.com"))
    client.post("/v1/messages", json=ask("refactor again"), headers=as_("matteo@akaion.com"))
    client.post("/v1/messages", json=ask(f"cliente {CF}"), headers=as_("luca@akaion.com"))
    client.post("/v1/messages", json=ask("hello"), headers={"x-forwarded-email": "eve@x.it"})

    report = team_report(read_entries(gateway.ledger), local={"local-gpu"})

    people = {p["subject"]: p for p in report["people"]}
    assert people["matteo@akaion.com"] | {"last_seen": "", "groups": []} == {
        "subject": "matteo@akaion.com",
        "groups": [],
        "requests": 2,
        "outside": 2,
        "kept_in": 0,
        "held": 0,
        "restricted": 0,
        "tokens_in": 2 * 912,
        "tokens_out": 2 * 40,
        "sessions": 2,
        "last_seen": "",
    }
    assert (people["luca@akaion.com"]["kept_in"], people["luca@akaion.com"]["outside"]) == (1, 0)
    assert report["totals"]["refused_logins"] == 1
    assert {s["id"]: s["inside"] for s in report["substrates"]} == {
        "frontier": False,
        "local-gpu": True,
    }
    page = render_html(report)
    assert "matteo@akaion.com" in page and "<script" not in page


def test_the_daemon_serves_the_report_it_would_print(gateway):
    from runner.kernel_api import kernel_router

    client = gateway(policy())
    client.post("/v1/messages", json=ask("refactor"))
    client.app.include_router(kernel_router(None))

    report = client.get("/api/kernel/report?days=1").json()

    assert report["chain_ok"] and report["totals"]["outside"] == 1
    assert report["totals"]["tokens_out"] == 40


def test_pushing_a_report_sends_numbers_and_the_key_and_nothing_else(gateway, monkeypatch):
    import httpx as real
    from typer.testing import CliRunner

    from runner.cli import app

    client = gateway(policy())
    client.post("/v1/messages", json=ask(f"cliente {CF}"))
    sent: dict = {}

    def post(url, **kwargs):
        sent.update(url=url, **kwargs)
        return real.Response(204, request=real.Request("POST", url))

    monkeypatch.setattr(real, "post", post)
    monkeypatch.setenv("ANNONA_REPORT_KEY", "k1")

    result = CliRunner().invoke(
        app, ["report", "--push", "https://example.test/annona/reports", "--machine", "mac-test"]
    )

    assert result.exit_code == 0, result.output
    assert sent["headers"] == {"X-Annona-Key": "k1"}
    assert (
        sent["json"]["machine"] == "mac-test" and sent["json"]["report"]["totals"]["kept_in"] == 1
    )
    assert CF not in json.dumps(sent["json"])


def test_a_local_model_that_is_off_is_not_reported_as_a_missing_rule():
    from runner.audit.metrics import hold_reason

    off = "no permitted substrate is available, and the rule holds rather than downgrades"
    assert hold_reason(off) == "unavailable"
    assert (
        hold_reason("no rule covers class restricted, and the policy is default-deny") == "no_rule"
    )
    assert (
        hold_reason("no permitted substrate is available and this material is sealed: x")
        == "sealed"
    )


# ── Pasted images ─────────────────────────────────────────────────────────────


def picture(data: str) -> dict:
    """A request with one pasted image, the way Claude Code sends a screenshot."""
    import base64

    encoded = base64.b64encode(data.encode()).decode()
    source = {"type": "base64", "media_type": "image/png", "data": encoded}
    return ask("what does this show?") | {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": source},
                    {"type": "text", "text": "what does this show?"},
                ],
            }
        ]
    }


def test_a_tax_code_inside_a_screenshot_keeps_the_request_in(gateway, monkeypatch):
    monkeypatch.setattr("runner.gateway_api.ocr_image", lambda path, opts: (f"Cliente {CF}", ""))
    client = gateway(policy())

    answer = client.post("/v1/messages", json=picture("a screenshot of the customer list"))

    assert answer.status_code == 200
    assert answer.headers["x-annona-substrate"] == "local-gpu"
    assert gateway.sent == [], "the screenshot must not reach Claude"


def test_a_screenshot_with_nothing_sensitive_still_reaches_claude(gateway, monkeypatch):
    monkeypatch.setattr("runner.gateway_api.ocr_image", lambda path, opts: ("Save  Cancel", ""))
    client = gateway(policy() | {"media": {"unread": "restricted"}})

    answer = client.post("/v1/messages", json=picture("a screenshot of a dialog"))

    assert answer.headers["x-annona-substrate"] == "frontier"
    assert len(gateway.sent) == 1


def test_an_image_nobody_could_read_takes_the_class_the_policy_names(gateway, monkeypatch):
    monkeypatch.setattr("runner.gateway_api.ocr_image", lambda path, opts: ("", "no OCR here"))

    strict = gateway(policy() | {"media": {"unread": "restricted"}})
    kept = strict.post("/v1/messages", json=picture("unreadable, strict policy"))
    assert kept.headers["x-annona-substrate"] == "local-gpu"
    assert gateway.sent == []

    silent = gateway(policy())
    crossed = silent.post("/v1/messages", json=picture("unreadable, policy says nothing"))
    assert crossed.headers["x-annona-substrate"] == "frontier", "unchanged without media.unread"


def test_a_misspelt_media_setting_is_refused_not_ignored(gateway):
    client = gateway(policy() | {"media": {"unred": "restricted"}})

    answer = client.post("/v1/messages", json=ask("hello"))

    assert answer.status_code == 503 and "media" in answer.json()["error"]["message"]
