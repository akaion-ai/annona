"""The organisation's own policy and report server: ``annona org serve``.

The same two endpoints akaion.com offers, for a company that keeps them inside
its network. ``annona policy pull`` and ``annona report --push`` talk to it
unchanged. One directory holds everything::

    <dir>/keys.yaml            org: key      (one line per organisation)
    <dir>/policies/<org>.yaml  the policy each organisation's PCs pull
    <dir>/reports/<org>/<machine>.json   the last report of each machine

- ``GET  /api/v1/annona/policy``  — ``X-Annona-Key`` names the organisation;
  its policy as ``text/yaml`` with ``ETag: "<sha256>"``, 304 on a matching
  ``If-None-Match``, 403 for an unknown key, 404 when it has no policy.
- ``POST /api/v1/annona/reports`` — ``{machine, days, report}``, kept per
  organisation and machine.
- ``GET  /api/v1/annona/reports?org=<org>`` — the organisation's machines
  summed, for whoever holds ``ANNONA_ORG_ADMIN_KEY`` (``X-Annona-Admin-Key``).

A policy that does not validate is never served: checked at start (the server
refuses to start) and again whenever the file's bytes change.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from runner import __version__
from runner.policy.loader import PolicyError, load_policy

__all__ = ["OrgServerError", "create_org_app", "load_keys"]

PREFIX = "/api/v1/annona"
_ORG = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")
_SUMS = ("requests", "outside", "kept_in", "held")


class OrgServerError(Exception):
    """The directory cannot be served as it is."""


class ReportIn(BaseModel):
    machine: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_][\w.\-]*$")
    days: int = Field(ge=1, le=366)
    report: dict[str, Any]


def load_keys(path: Path) -> dict[str, str]:
    """``org → key`` from ``keys.yaml``. Every line valid, or none is used."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise OrgServerError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise OrgServerError(f"{path} must map each organisation to its key")
    keys: dict[str, str] = {}
    for org, key in raw.items():
        # The organisation's name becomes a file name: [a-z0-9-] only.
        if not isinstance(org, str) or not _ORG.match(org):
            raise OrgServerError(f"{path}: {org!r} is not an organisation name ([a-z0-9-])")
        if not isinstance(key, str) or len(key) < 16:
            raise OrgServerError(f"{path}: the key of {org} must be a string of 16+ characters")
        keys[org] = key
    if len(set(keys.values())) != len(keys):
        raise OrgServerError(f"{path}: two organisations share a key")
    return keys


def _validated(path: Path) -> None:
    try:
        load_policy(path)
    except PolicyError as exc:
        raise OrgServerError(f"{path} is not a valid policy: {exc}") from exc


def create_org_app(directory: Path, *, admin_key: str = "") -> FastAPI:
    """Check ``directory`` and build the app. Raises :class:`OrgServerError`."""
    directory = Path(directory)
    keys = load_keys(directory / "keys.yaml")
    policies = directory / "policies"
    reports = directory / "reports"
    good: set[str] = set()  # sha256 of policy bytes that validated
    for org in keys:
        path = policies / f"{org}.yaml"
        if path.is_file():
            _validated(path)
            good.add(hashlib.sha256(path.read_bytes()).hexdigest())

    app = FastAPI(
        title="Annona org server",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def org_of(given: str | None) -> str:
        found = None
        if given:
            # Every key is compared, always: the time taken says nothing about
            # which one came close.
            for org, key in keys.items():
                if secrets.compare_digest(given.encode(), key.encode()):
                    found = org
        if found is None:
            raise HTTPException(403, "missing or wrong X-Annona-Key")
        return found

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "annona-org", "version": __version__}

    @app.get(f"{PREFIX}/policy")
    def policy(
        x_annona_key: str | None = Header(None),
        if_none_match: str | None = Header(None),
    ) -> Response:
        org = org_of(x_annona_key)
        path = policies / f"{org}.yaml"
        if not path.is_file():
            raise HTTPException(404, f"no policy for {org}")
        body = path.read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        if digest not in good:
            # Edited since start: served only once it validates.
            try:
                _validated(path)
            except OrgServerError as exc:
                raise HTTPException(503, str(exc)) from exc
            good.add(digest)
        etag = f'"{digest}"'
        if if_none_match and etag in [t.strip() for t in if_none_match.split(",")]:
            return Response(status_code=304, headers={"ETag": etag})
        return Response(
            body, media_type="text/yaml", headers={"ETag": etag, "Cache-Control": "no-cache"}
        )

    @app.post(f"{PREFIX}/reports", status_code=204)
    def receive(body: ReportIn, x_annona_key: str | None = Header(None)) -> None:
        # ponytail: no body size cap beyond the proxy's; a keyed org could fill
        # the disk. Add one (or client_max_body_size) if keys leak.
        org = org_of(x_annona_key)
        folder = reports / org
        folder.mkdir(parents=True, exist_ok=True)
        record = {
            "machine": body.machine,
            "days": body.days,
            "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "report": body.report,
        }
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".report-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(tmp, folder / f"{body.machine}.json")

    @app.get(f"{PREFIX}/reports")
    def summary(
        org: str = Query(...), x_annona_admin_key: str | None = Header(None)
    ) -> dict[str, Any]:
        if not admin_key:
            raise HTTPException(503, "no admin key configured (ANNONA_ORG_ADMIN_KEY)")
        if not x_annona_admin_key or not secrets.compare_digest(
            x_annona_admin_key.encode(), admin_key.encode()
        ):
            raise HTTPException(403, "missing or wrong X-Annona-Admin-Key")
        if org not in keys:
            raise HTTPException(404, f"unknown organisation {org!r}")
        machines = []
        for path in sorted((reports / org).glob("*.json")):
            item = json.loads(path.read_text(encoding="utf-8"))
            report = item.get("report") or {}
            totals = report.get("totals") or {}
            machines.append(
                {
                    "machine": item.get("machine", path.stem),
                    "received_at": item.get("received_at", ""),
                    "days": item.get("days", 0),
                    "chain_ok": bool(report.get("chain_ok", False)),
                    **{k: int(totals.get(k, 0) or 0) for k in _SUMS},
                }
            )
        return {
            "org": org,
            "machines": machines,
            # One broken chain is enough to take the proof away from the whole picture.
            "chain_ok": bool(machines) and all(m["chain_ok"] for m in machines),
            "totals": {k: sum(m[k] for m in machines) for k in _SUMS},
        }

    return app
