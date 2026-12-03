"""The door Claude Code comes in through: ``POST /v1/messages``.

Claude Code is pointed here with ``ANTHROPIC_BASE_URL`` and keeps running its
own loop and its own tools on the developer's machine. What it cannot keep is
the choice of where each turn is served: every request carries the whole
transcript, so every request is classified, placed and recorded like any other
step — by the same :class:`~runner.placement.router.RoutingBackend` the agent
loop uses. Nothing about the decision is reimplemented here.

Three outcomes, as everywhere else:

- **placed on Anthropic** — the request is forwarded *byte for byte* and the
  answer streamed back untouched, so prompt caching, thinking and beta features
  keep working. This is the one thing a translation could not give.
- **placed on a substrate that is not Anthropic** (the local model) — the
  request is translated to the kernel's vocabulary, served, and translated back.
- **held** — a 403 that says why. Not a fallback.

One Claude Code session is one run: its working set lives as long as the
session, so a transcript that ``/compact`` has since summarised stays as
sensitive as the material it once carried.

Known limits, stated rather than discovered:

- Pasted images cross unclassified: the classifier reads text and paths.
- Only ``kind: anthropic`` is passed through verbatim; Claude on Vertex or
  Bedrock is served through the translation.
- ``/v1/messages/count_tokens`` is deliberately absent — counting tokens at the
  provider would send it the transcript before placement. Claude Code falls
  back to its own estimate.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from loguru import logger
from starlette.background import BackgroundTask

from runner.audit.ledger import Ledger
from runner.kernel.blocks import function_call_block, function_result_block, text_block
from runner.kernel.errors import BackendUnavailableError, ConfigurationError, PlacementHeldError
from runner.kernel.types import (
    Capabilities,
    Completion,
    CompletionRequest,
    Subject,
    ToolCall,
    ToolResult,
    ToolSpec,
    Turn,
)
from runner.policy.loader import PolicyError, default_policy, load_policy
from runner.policy.models import Policy, Substrate
from runner.services.enforcement import Enforcement, build_backend, policy_path
from runner.services.identity import PROXY_SECRET_HEADER, IdentityError, authenticate

__all__ = ["gateway_router"]

ANTHROPIC_API = "https://api.anthropic.com"
SESSION_HEADER = "x-claude-code-session-id"
MAX_SESSIONS = 512
"""Sessions whose working set is remembered. Beyond it the oldest is forgotten,
which lowers nothing that is still in its transcript: the payload is classified
again on every request."""

_NOT_FORWARDED = {
    "host",
    "content-length",
    "connection",
    "accept-encoding",
    "authorization",
    "x-api-key",
    PROXY_SECRET_HEADER.lower(),
}
_RELAYED = ("content-type", "request-id", "retry-after")


def _error(status: int, kind: str, message: str) -> JSONResponse:
    """An error in Anthropic's shape, which is what Claude Code prints."""
    return JSONResponse(
        status_code=status,
        content={"type": "error", "error": {"type": kind, "message": message}},
    )


# ── Anthropic wire → kernel vocabulary ────────────────────────────────────────


def _text_of(content: Any) -> str:
    """Every piece of text in a content value, however it is nested."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(filter(None, (_text_of(part) for part in content)))
    if isinstance(content, Mapping):
        kind = content.get("type")
        if kind == "text":
            return str(content.get("text", ""))
        if kind == "thinking":
            return str(content.get("thinking", ""))
        if kind in ("image", "document"):
            return f"[{kind}]"
        return json.dumps(content, ensure_ascii=False, default=str)
    return str(content)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _canonical(body: Mapping[str, Any]) -> CompletionRequest:
    """The request as the perimeter reads it: all of its text, in its shape.

    Everything that would cross is rendered — thinking included — because the
    class of a request is the class of its bytes, not of the parts that looked
    like material.
    """
    turns: list[Turn] = []
    called: dict[str, str] = {}  # tool_use id → tool name, for the result that follows
    for message in body.get("messages") or []:
        content = message.get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        blocks: list[Any] = []
        for part in parts:
            kind = part.get("type") if isinstance(part, Mapping) else None
            if kind == "tool_use":
                called[str(part.get("id", ""))] = str(part.get("name", ""))
                blocks.append(
                    function_call_block(
                        ToolCall(
                            id=str(part.get("id", "")),
                            name=str(part.get("name", "")),
                            arguments=_mapping(part.get("input")),
                        )
                    )
                )
            elif kind == "tool_result":
                blocks.append(
                    function_result_block(
                        ToolResult(
                            call_id=str(part.get("tool_use_id", "")),
                            name=called.get(str(part.get("tool_use_id", ""))) or "tool",
                            content=_text_of(part.get("content")),
                            is_error=bool(part.get("is_error", False)),
                        )
                    )
                )
            else:
                text = _text_of(part)
                if text:
                    blocks.append(text_block(text))
        if blocks:
            assistant = message.get("role") == "assistant"
            turns.append(Turn(role="assistant" if assistant else "user", blocks=tuple(blocks)))

    tools = tuple(
        ToolSpec(
            name=str(tool.get("name", "")),
            description=str(tool.get("description", "")),
            schema=tool["input_schema"],
        )
        for tool in body.get("tools") or []
        # Server tools (web search and the like) have no schema and exist only
        # at Anthropic: a local model is not offered what it cannot call.
        if isinstance(tool.get("input_schema"), Mapping)
    )
    return CompletionRequest(
        system=_text_of(body.get("system") or ""),
        transcript=tuple(turns),
        tools=tools,
        max_tokens=int(body.get("max_tokens") or 4096),
    )


# ── Kernel vocabulary → Anthropic wire ────────────────────────────────────────


def _message(completion: Completion, model: str) -> dict[str, Any]:
    content: list[dict[str, Any]] = [
        {"type": "text", "text": text} for text in completion.text_parts if text
    ]
    content += [
        {
            "type": "tool_use",
            "id": call.id or f"toolu_{uuid.uuid4().hex[:24]}",
            "name": call.name,
            "input": dict(call.arguments),
        }
        for call in completion.tool_calls
    ]
    usage = completion.usage
    return {
        "id": f"msg_annona_{uuid.uuid4().hex[:20]}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content or [{"type": "text", "text": ""}],
        "stop_reason": "end_turn" if completion.stop_reason == "error" else completion.stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
        },
    }


def _sse(message: dict[str, Any]) -> Iterator[bytes]:
    """A finished message, replayed as the event sequence Claude Code expects.

    ponytail: the local answer arrives whole, after the model has finished, so
    the terminal shows nothing until then. Stream the local backends when that
    wait is what people complain about.
    """

    def event(name: str, data: dict[str, Any]) -> bytes:
        return f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode()

    usage = message["usage"]
    start = {**message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 0}}
    yield event("message_start", {"message": start})
    for index, block in enumerate(message["content"]):
        if block["type"] == "tool_use":
            opened = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            opened = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        yield event("content_block_start", {"index": index, "content_block": opened})
        yield event("content_block_delta", {"index": index, "delta": delta})
        yield event("content_block_stop", {"index": index})
    yield event(
        "message_delta",
        {
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": usage["output_tokens"]},
        },
    )
    yield event("message_stop", {})


# ── The substrate that forwards instead of translating ────────────────────────


class _Passthrough:
    """Anthropic, served with the request exactly as Claude Code wrote it.

    The raw bytes go out only for the very request object the router was handed
    — the one it classified. A redacted or briefed request is a *different*
    object by construction, and for it the bytes Claude Code wrote are precisely
    what must not cross: that one goes through the ordinary adapter instead.
    """

    name = "anthropic-passthrough"
    capabilities = Capabilities(
        native_tools=True, parallel_tool_calls=True, context_window=200_000, is_local=False
    )

    def __init__(
        self,
        classified: CompletionRequest,
        send: Callable[[], httpx.Response],
        translated: Any | None,
    ) -> None:
        self._classified = classified
        self._send = send
        self._translated = translated
        self.response: httpx.Response | None = None

    def complete(self, request: CompletionRequest) -> Completion:
        if request is not self._classified:
            if self._translated is None:
                raise BackendUnavailableError(
                    "a redacted request needs this substrate's own key (api_key_env)"
                )
            completion: Completion = self._translated.complete(request)
            return completion
        try:
            self.response = self._send()
        except httpx.TransportError as exc:
            raise BackendUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        return Completion()


class _NoAdapter:
    """Stands where a substrate's adapter could not be built."""

    capabilities = Capabilities()

    def __init__(self, reason: str) -> None:
        self.name = "unavailable"
        self._reason = reason

    def complete(self, request: CompletionRequest) -> Completion:
        raise BackendUnavailableError(self._reason)


# ── Routes ────────────────────────────────────────────────────────────────────


def gateway_router(*, transport: httpx.BaseTransport | None = None) -> APIRouter:
    """Build the gateway routes. ``transport`` replaces the network in tests."""
    router = APIRouter(tags=["gateway"])
    upstream = httpx.Client(transport=transport, timeout=httpx.Timeout(600.0, connect=10.0))
    sessions: OrderedDict[tuple[Any, ...], Enforcement] = OrderedDict()
    sessions_lock = threading.Lock()

    def perimeter(policy: Policy, subject: Subject, session: str, stamp: int) -> Enforcement:
        key = (session, subject.id, subject.groups, stamp)
        with sessions_lock:
            found = sessions.get(key) if session else None
            if found is not None:
                sessions.move_to_end(key)
                return found
        backends: dict[str, Any] = {}
        for substrate in policy.substrates:
            try:
                backends[substrate.id] = build_backend(substrate)
            except (ConfigurationError, ImportError) as exc:
                # An Anthropic substrate with no key of its own is still usable:
                # the developer's own login is forwarded. Anything else simply
                # fails when asked, and the rule decides what happens then.
                backends[substrate.id] = _NoAdapter(str(exc))
        built = Enforcement.for_run(
            policy=policy, subject=subject, run_id=session or None, backends=backends
        )
        if session:
            with sessions_lock:
                sessions[key] = built
                while len(sessions) > MAX_SESSIONS:
                    sessions.popitem(last=False)
        return built

    def sender(
        substrate: Substrate, request: Request, raw: bytes, policy: Policy, subject: Subject
    ) -> Callable[[], httpx.Response]:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _NOT_FORWARDED}
        for provider in policy.identity.providers:
            headers.pop(provider.email_header.lower(), None)
            headers.pop(provider.groups_header.lower(), None)
        headers["accept-encoding"] = "identity"
        key = os.environ.get(substrate.api_key_env or "ANTHROPIC_API_KEY", "")
        local = request.client is not None and request.client.host in ("127.0.0.1", "::1")
        if key and subject.anonymous and not local:
            # Otherwise the daemon is an open relay for the company's key to
            # anything that can reach the port.
            raise BackendUnavailableError(
                f"substrate {substrate.id!r} is paid for by a company key, which is not "
                "lent to an anonymous caller from the network: set identity.required"
            )
        if key:
            headers["x-api-key"] = key
        elif any(p.kind == "jwt" for p in policy.identity.providers):
            # The bearer token is the company's, proving who the developer is.
            # Forwarding it would hand a company credential to the provider.
            raise BackendUnavailableError(
                f"substrate {substrate.id!r} has no key of its own, and the caller's "
                "token is an identity token: set api_key_env"
            )
        else:
            # The developer's own Claude login (or key), exactly as sent.
            for name in ("authorization", "x-api-key"):
                if name in request.headers:
                    headers[name] = request.headers[name]
        url = (substrate.endpoint or ANTHROPIC_API).rstrip("/") + "/v1/messages"

        def send() -> httpx.Response:
            outbound = upstream.build_request(
                "POST", url, content=raw, headers=headers, params=dict(request.query_params)
            )
            return upstream.send(outbound, stream=True)

        return send

    @router.post("/v1/messages")
    async def messages(request: Request) -> Response:
        raw = await request.body()
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("the body is not an object")
        except ValueError as exc:
            return _error(400, "invalid_request_error", f"not a Messages request: {exc}")
        # The decision and the local model are blocking; the event loop is not
        # theirs to hold.
        from starlette.concurrency import run_in_threadpool  # noqa: PLC0415

        return await run_in_threadpool(serve, request, raw, body)

    def serve(request: Request, raw: bytes, body: dict[str, Any]) -> Response:
        path = policy_path()
        try:
            policy = load_policy(path) if path.exists() else default_policy()
        except PolicyError as exc:
            # A policy that does not load decides nothing, so nothing is served.
            return _error(503, "api_error", f"Annona: the policy does not load ({exc})")
        stamp = path.stat().st_mtime_ns if path.exists() else 0

        try:
            subject = authenticate(policy.identity, request.headers)
        except IdentityError as exc:
            Ledger(path.parent / "ledger.jsonl").record(
                "identity",
                outcome="refused",
                klass=policy.default_class,
                detail={"reason": str(exc), "surface": "gateway"},
            )
            return _error(401, "authentication_error", f"Annona: {exc}")

        enforcement = perimeter(policy, subject, request.headers.get(SESSION_HEADER, ""), stamp)
        canonical = _canonical(body)
        passthroughs: dict[str, _Passthrough] = {}
        backends = dict(enforcement.backends)
        for substrate in enforcement.policy.substrates:
            if substrate.kind.lower() != "anthropic":
                continue
            translated = backends.get(substrate.id)
            try:
                send = sender(substrate, request, raw, enforcement.policy, subject)
            except BackendUnavailableError as exc:
                backends[substrate.id] = _NoAdapter(str(exc))
                continue
            passthroughs[substrate.id] = backends[substrate.id] = _Passthrough(
                canonical, send, None if isinstance(translated, _NoAdapter) else translated
            )

        routing = replace(enforcement, backends=backends).backend()
        try:
            completion = routing.complete(canonical)
        except PlacementHeldError as exc:
            why = enforcement.working_set.reason
            logger.warning(f"gateway: held for {subject.id or 'anonymous'}: {exc}")
            return _error(
                403,
                "permission_error",
                f"Annona held this step ({enforcement.klass.label}): {exc}"
                + (f" — {why}" if why else "")
                + ". Nothing was sent. Start a new session to work on something else.",
            )

        placement = routing.last_placement
        placed = placement.substrate if placement else ""
        marks = {"x-annona-substrate": placed, "x-annona-class": enforcement.klass.label}
        through = passthroughs.get(placed)
        if through is not None and through.response is not None:
            answer = through.response
            relayed = {k: answer.headers[k] for k in _RELAYED if k in answer.headers}
            return StreamingResponse(
                answer.iter_raw(),
                status_code=answer.status_code,
                headers={**relayed, **marks},
                background=BackgroundTask(answer.close),
            )

        served_by = enforcement.registry.get(placed)
        message = _message(completion, served_by.model if served_by else placed)
        if body.get("stream"):
            return StreamingResponse(_sse(message), media_type="text/event-stream", headers=marks)
        return JSONResponse(message, headers=marks)

    return router
