"""One gateway for the office: only /v1/, only with identity, people kept apart."""

from __future__ import annotations

import httpx
import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from runner.central_gateway import create_gateway_app, is_loopback, serve
from runner.local_api import LocalAPIServer
from tests.test_gateway import CF, ask, policy

pytestmark = pytest.mark.unit

SECRET = {"x-annona-proxy-secret": "s3"}


def with_identity(document: dict, *, kind: str = "proxy") -> dict:
    provider = (
        {"kind": "proxy", "secret_env": "ANNONA_PROXY_SECRET"}
        if kind == "proxy"
        else {
            "kind": "jwt",
            "issuer": "https://id.example",
            "audience": "annona",
            "jwks_url": "https://id.example/jwks",
        }
    )
    return {**document, "identity": {"required": True, "providers": [provider]}}


@pytest.fixture
def central(tmp_path, monkeypatch):
    monkeypatch.setenv("ANNONA_HOME", str(tmp_path))
    monkeypatch.setenv("TEAM_KEY", "sk-team")
    monkeypatch.setenv("ANNONA_PROXY_SECRET", "s3")
    sent: list[httpx.Request] = []

    def anthropic(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(b"event: message_stop\ndata: {}\n\n"),
        )

    def start(document: dict) -> TestClient:
        (tmp_path / "policy.yaml").write_text(yaml.safe_dump(document))
        app = create_gateway_app(transport=httpx.MockTransport(anthropic))
        return TestClient(app, client=("10.0.0.7", 50000))

    start.sent = sent  # type: ignore[attr-defined]
    start.home = tmp_path  # type: ignore[attr-defined]
    return start


def as_(email: str) -> dict:
    return {"x-forwarded-email": email, **SECRET}


def test_only_the_gateway_and_health_are_served(central):
    client = central(with_identity(policy()))
    paths = {getattr(r, "path", "") for r in client.app.routes}

    assert paths and all(p.startswith("/v1/") or p == "/health" for p in paths)
    assert client.get("/health").status_code == 200
    for path in ("/", "/api/kernel/status", "/api/brain/notes", "/metrics", "/docs"):
        assert client.get(path).status_code == 404, path
    assert client.get("/openapi.json").status_code == 404


def test_a_request_with_no_identity_is_refused(central):
    client = central(with_identity(policy()))

    answer = client.post("/v1/messages", json=ask("refactor"))

    assert answer.status_code == 401
    assert central.sent == []


def test_a_policy_that_drops_identity_after_start_stops_the_gateway(central):
    client = central(with_identity(policy()))
    (central.home / "policy.yaml").write_text(yaml.safe_dump(policy()))

    answer = client.post("/v1/messages", json=ask("refactor"), headers=as_("a@x.it"))

    assert answer.status_code == 503 and "identity.required" in answer.text
    assert central.sent == []


def test_two_people_with_the_same_session_id_keep_separate_working_sets(central):
    client = central(with_identity(policy()))
    session = {"x-claude-code-session-id": "same"}

    client.post("/v1/messages", json=ask(f"cliente {CF}"), headers={**as_("a@x.it"), **session})
    alice = client.post("/v1/messages", json=ask("go on"), headers={**as_("a@x.it"), **session})
    bob = client.post("/v1/messages", json=ask("go on"), headers={**as_("b@x.it"), **session})

    assert alice.headers["x-annona-substrate"] == "local-gpu"
    assert bob.headers["x-annona-substrate"] == "frontier"


@pytest.fixture
def no_server(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the server must not start")

    monkeypatch.setattr(uvicorn, "run", refuse)


@pytest.mark.parametrize(
    "document, secret, expected",
    [
        (policy(), "s3", "identity.required"),
        (with_identity(policy()), "", "ANNONA_PROXY_SECRET"),
    ],
)
def test_it_will_not_start_without_identity_nobody_can_forge(
    central, monkeypatch, no_server, document, secret, expected
):
    central(document)
    monkeypatch.setenv("ANNONA_PROXY_SECRET", secret)

    with pytest.raises(SystemExit, match=expected):
        serve("127.0.0.1", 0, behind_tls_proxy=False)


def test_it_will_not_listen_on_the_network_in_clear(central, no_server):
    central(with_identity(policy(), kind="jwt"))

    with pytest.raises(SystemExit, match="--behind-tls-proxy"):
        serve("0.0.0.0", 0, behind_tls_proxy=False)


def test_with_a_jwt_provider_and_tls_in_front_it_starts(central, monkeypatch):
    central(with_identity(policy(), kind="jwt"))
    started: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.update(kw))

    serve("0.0.0.0", 7071, behind_tls_proxy=True)

    assert started["host"] == "0.0.0.0" and started["port"] == 7071


def test_annona_bind_beyond_loopback_does_not_expose_the_local_api(monkeypatch):
    monkeypatch.delenv("ANNONA_BIND_CONTAINER", raising=False)
    monkeypatch.setenv("ANNONA_BIND", "0.0.0.0")
    server = LocalAPIServer(brain=None, sync=None)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="annona gateway serve"):
        server.start()


def test_loopback_is_recognised():
    assert all(map(is_loopback, ("127.0.0.1", "::1", "localhost", "127.0.0.2")))
    assert not any(map(is_loopback, ("0.0.0.0", "10.0.0.7", "gateway.lan", "::")))
