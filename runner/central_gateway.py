"""One gateway for the whole office: ``annona gateway serve``.

The daemon on a laptop serves everything on loopback — the window, the tools
that read files, the kernel — because the only thing that can reach it is the
person sitting at it. A gateway on a server is reached by every PC in the
building, so it serves the gateway's routes (everything under ``/v1/``) and a
health check, and nothing else.

It refuses to start, and refuses each request if the policy is later changed,
unless the policy requires identity and names a provider the network cannot
forge: a ``jwt`` issuer, or a ``proxy`` whose shared secret is actually set.
Without that every request is "anonymous", and the company's key would be lent
to whoever can reach the port.

TLS is not done here. A bind beyond loopback is refused unless the operator
says a reverse proxy terminates TLS in front of it (``--behind-tls-proxy``):
tokens and proxy secrets must not cross the LAN in clear.
"""

from __future__ import annotations

import ipaddress
import os
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from runner import __version__
from runner.policy.loader import PolicyError, default_policy, load_policy
from runner.policy.models import Policy
from runner.services.enforcement import policy_path

if TYPE_CHECKING:
    import httpx

__all__ = ["create_gateway_app", "is_loopback", "network_refusal", "refusal"]

GATEWAY_PREFIX = "/v1/"
HEALTH = "/health"


def is_loopback(host: str) -> bool:
    """``127.0.0.1``, ``::1`` or ``localhost``; anything else reaches a network."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a hostname resolves to who knows what: treat as network


def refusal(policy: Policy) -> str | None:
    """Why this policy cannot run a shared gateway, or ``None`` if it can."""
    identity = policy.identity
    if not identity.required:
        return (
            "a shared gateway needs identity.required: true in the policy — "
            "otherwise every caller is anonymous and the company's key is lent to the network"
        )
    usable = [
        p.kind
        for p in identity.providers
        if p.kind == "jwt" or (p.kind == "proxy" and os.environ.get(p.secret_env, ""))
    ]
    if not usable:
        missing = ", ".join(p.secret_env for p in identity.providers if p.kind == "proxy")
        return (
            "no identity provider can prove anyone: add a jwt provider, or set the proxy's "
            f"secret in the environment ({missing or 'secret_env'})"
        )
    return None


def network_refusal(host: str, behind_tls_proxy: bool) -> str | None:
    """Why ``host`` may not be bound, or ``None``."""
    if is_loopback(host) or behind_tls_proxy:
        return None
    return (
        f"refusing to listen on {host} in clear: put a reverse proxy that terminates TLS in "
        "front of it and pass --behind-tls-proxy, or bind 127.0.0.1"
    )


def _current_policy() -> Policy:
    path = policy_path()
    return load_policy(path) if path.exists() else default_policy()


def create_gateway_app(*, transport: httpx.BaseTransport | None = None) -> FastAPI:
    """The gateway's routes and ``/health``, nothing of the local API.

    ``transport`` replaces the network in tests (see :func:`gateway_router`).
    """
    from runner.gateway_api import gateway_router  # noqa: PLC0415 — heavy, only when serving

    app = FastAPI(
        title="Annona gateway",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(gateway_router(transport=transport))

    @app.get(HEALTH)
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "annona-gateway", "version": __version__}

    # The allow-list: whatever the gateway router serves under /v1/ (today
    # /v1/messages, tomorrow any other ingress) plus /health. A route added to
    # the router outside /v1/ is dropped here, not exposed by accident.
    app.router.routes = [
        r
        for r in app.router.routes
        if getattr(r, "path", "").startswith(GATEWAY_PREFIX) or getattr(r, "path", "") == HEALTH
    ]

    @app.middleware("http")
    async def identity_still_required(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        # The policy is re-read on every request (`annona policy pull` may have
        # replaced it since start), so the start-up check is repeated here.
        # ponytail: one extra YAML load per request; cache on mtime if it shows.
        if request.url.path.startswith(GATEWAY_PREFIX):
            try:
                why = refusal(_current_policy())
            except PolicyError as exc:
                why = f"the policy does not load ({exc})"
            if why:
                return JSONResponse(
                    {"type": "error", "error": {"type": "api_error", "message": f"Annona: {why}"}},
                    status_code=503,
                )
        return await call_next(request)

    return app


def serve(host: str, port: int, *, behind_tls_proxy: bool) -> None:
    """Check, then serve until interrupted. Raises :class:`SystemExit` with the reason."""
    import uvicorn  # noqa: PLC0415

    why = network_refusal(host, behind_tls_proxy)
    if why is None:
        try:
            why = refusal(_current_policy())
        except PolicyError as exc:
            why = f"the policy does not load ({exc})"
    if why:
        raise SystemExit(f"annona gateway: {why}")
    print(f"Annona gateway on {host}:{port}: /v1/ and /health only")
    uvicorn.run(create_gateway_app(), host=host, port=port, log_level="warning")
