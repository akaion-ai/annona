"""The organisation's own policy and report server, spoken to by the real client."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from runner.org_server import OrgServerError, create_org_app
from tests.test_org_policy import document

pytestmark = pytest.mark.unit

ACME, BETA = "acme-key-0123456789", "beta-key-0123456789"


@pytest.fixture
def org_dir(tmp_path):
    root = tmp_path / "org"
    (root / "policies").mkdir(parents=True)
    (root / "keys.yaml").write_text(yaml.safe_dump({"acme": ACME, "beta": BETA}))
    (root / "policies" / "acme.yaml").write_text(yaml.safe_dump(document()))
    return root


@pytest.fixture
def client(org_dir):
    return TestClient(create_org_app(org_dir, admin_key="admin-key"))


def test_policy_with_etag_and_304(client, org_dir):
    body = (org_dir / "policies" / "acme.yaml").read_bytes()
    etag = f'"{hashlib.sha256(body).hexdigest()}"'

    first = client.get("/api/v1/annona/policy", headers={"X-Annona-Key": ACME})
    again = client.get(
        "/api/v1/annona/policy", headers={"X-Annona-Key": ACME, "If-None-Match": etag}
    )

    assert first.status_code == 200 and first.content == body
    assert first.headers["etag"] == etag and first.headers["content-type"].startswith("text/yaml")
    assert again.status_code == 304


def test_unknown_key_is_403_and_an_org_without_policy_is_404(client):
    assert client.get("/api/v1/annona/policy", headers={"X-Annona-Key": "nope"}).status_code == 403
    assert client.get("/api/v1/annona/policy").status_code == 403
    assert client.get("/api/v1/annona/policy", headers={"X-Annona-Key": BETA}).status_code == 404


def test_an_invalid_policy_refuses_the_start(org_dir):
    (org_dir / "policies" / "beta.yaml").write_text("version: 1\nclasses: nope\n")

    with pytest.raises(OrgServerError, match="beta.yaml"):
        create_org_app(org_dir)


def test_a_policy_broken_after_start_is_not_served(client, org_dir):
    (org_dir / "policies" / "acme.yaml").write_text("version: 1\nclasses: nope\n")

    assert client.get("/api/v1/annona/policy", headers={"X-Annona-Key": ACME}).status_code == 503


@pytest.mark.parametrize("keys", [{"Bad Org": ACME}, {"acme": "short"}, {"a": ACME, "b": ACME}])
def test_a_bad_keys_file_refuses_the_start(org_dir, keys):
    (org_dir / "keys.yaml").write_text(yaml.safe_dump(keys))

    with pytest.raises(OrgServerError):
        create_org_app(org_dir)


def test_reports_are_stored_per_org_and_machine_and_kept_apart(client, org_dir):
    def push(key: str, machine: str, requests: int) -> int:
        report = {"totals": {"requests": requests, "outside": 1}, "chain_ok": True}
        return client.post(
            "/api/v1/annona/reports",
            json={"machine": machine, "days": 7, "report": report},
            headers={"X-Annona-Key": key},
        ).status_code

    assert push(ACME, "pc-1", 3) == 204 and push(ACME, "pc-2", 4) == 204
    assert push(BETA, "pc-1", 99) == 204
    assert push("nope", "pc-9", 1) == 403
    assert push(ACME, "../beta/pc-1", 1) == 422

    stored = json.loads((org_dir / "reports" / "acme" / "pc-1.json").read_text())
    assert stored["machine"] == "pc-1" and stored["report"]["totals"]["requests"] == 3

    admin = {"X-Annona-Admin-Key": "admin-key"}
    acme = client.get("/api/v1/annona/reports?org=acme", headers=admin).json()
    assert [m["machine"] for m in acme["machines"]] == ["pc-1", "pc-2"]
    assert acme["totals"]["requests"] == 7 and acme["chain_ok"]
    assert (
        client.get("/api/v1/annona/reports?org=beta", headers=admin).json()["totals"]["requests"]
        == 99
    )


def test_the_summary_needs_the_admin_key(client, org_dir):
    url = "/api/v1/annona/reports?org=acme"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"X-Annona-Key": ACME}).status_code == 403
    assert client.get(url, headers={"X-Annona-Admin-Key": "wrong"}).status_code == 403
    no_admin = TestClient(create_org_app(org_dir))
    assert no_admin.get(url, headers={"X-Annona-Admin-Key": ""}).status_code == 503


def test_the_real_client_pulls_and_pushes_unchanged(client, org_dir, tmp_path, monkeypatch):
    """`annona policy pull` and `annona report --push`, against this server."""
    from runner.cli import app

    monkeypatch.setenv("ANNONA_HOME", str(tmp_path / "home"))

    def get(url, **kwargs):
        return client.get(httpx.URL(url).raw_path.decode(), headers=kwargs.get("headers"))

    def post(url, **kwargs):
        return client.post(httpx.URL(url).path, json=kwargs["json"], headers=kwargs.get("headers"))

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    base = "https://org.example/api/v1/annona"

    pulled = CliRunner().invoke(app, ["policy", "pull", f"{base}/policy", "--key", ACME])
    monkeypatch.setenv("ANNONA_REPORT_KEY", ACME)
    pushed = CliRunner().invoke(app, ["report", "--push", f"{base}/reports", "--machine", "pc-7"])

    assert pulled.exit_code == 0, pulled.output
    assert (tmp_path / "home" / "policy.yaml").is_file()
    assert pushed.exit_code == 0, pushed.output
    assert (org_dir / "reports" / "acme" / "pc-7.json").is_file()
