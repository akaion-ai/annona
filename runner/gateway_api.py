"""The door coding agents come in through: ``POST /v1/messages`` for Claude
Code, ``POST /v1/responses`` for Codex (OpenAI's Responses API).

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
- **held** — an error that says why. Not a fallback.

One Claude Code session is one run: its working set lives as long as the
session, so a transcript that ``/compact`` has since summarised stays as
sensitive as the material it once carried.

Known limits, stated rather than discovered:

- Pasted images and PDFs are read here, on this machine, before placement:
  the text in them (OCR, the text layer) is classified like any other text.
  One that could not be read takes the class the policy names in
  ``media.unread``; with no such line it crosses unclassified, as before.
- Only ``kind: anthropic`` (for ``/v1/messages``) and ``kind: openai`` (for
  ``/v1/responses``) are passed through verbatim; everything else, Claude on
  Vertex or Bedrock included, is served through the translation.
- ``/v1/chat/completions`` is not served: Codex speaks only the Responses API.
- ``/v1/messages/count_tokens`` is deliberately absent — counting tokens at the
  provider would send it the transcript before placement. Claude Code falls
  back to its own estimate.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import httpx
from datapizza.type import FunctionCallResultBlock, TextBlock
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from loguru import logger

from runner.audit.ledger import Ledger
from runner.kernel.blocks import (
    block_text,
    function_call_block,
    function_result_block,
    text_block,
)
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
from runner.tools.extractors.images import ocr_image
from runner.tools.extractors.types import ReadOptions

__all__ = ["gateway_router"]

ANTHROPIC_API = "https://api.anthropic.com"
OPENAI_API = "https://api.openai.com/v1"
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


# ── Images and documents ──────────────────────────────────────────────────────

MAX_MEDIA_CHARS = 20_000
_media_seen: OrderedDict[str, str | None] = OrderedDict()
_media_lock = threading.Lock()


def _read_media(kind: str, media_type: str, data: bytes) -> str | None:
    """The text inside one image or PDF, or ``None`` when it could not be read."""
    if kind == "document" or media_type == "application/pdf":
        try:
            from pypdf import PdfReader  # noqa: PLC0415 — only a pasted PDF needs it

            pages = PdfReader(io.BytesIO(data)).pages
            text = "\n".join(page.extract_text() or "" for page in pages)
        except Exception as exc:  # noqa: BLE001 — unreadable is an answer, not a crash
            logger.debug(f"gateway: a pasted document could not be read: {exc}")
            return None
        # A scan has pages and no text layer: that is not "empty", it is unread.
        return text if text.strip() else None
    with tempfile.NamedTemporaryFile(suffix=".img") as handle:
        handle.write(data)
        handle.flush()
        text, note = ocr_image(Path(handle.name), ReadOptions(ocr="always"))
    if note and not text.strip():
        logger.debug(f"gateway: a pasted image could not be read: {note}")
        return None
    return text


def _media_text(part: Mapping[str, Any]) -> str | None:
    """What one ``image``/``document`` block says, read once per distinct file.

    Every request carries the whole transcript, so the same screenshot arrives
    on every turn of its session: the reading is remembered by digest.
    """
    source = part.get("source")
    if not isinstance(source, Mapping) or source.get("type") != "base64":
        return None  # by URL or by file id: the bytes are not here to read
    encoded = str(source.get("data", ""))
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    with _media_lock:
        if digest in _media_seen:
            _media_seen.move_to_end(digest)
            return _media_seen[digest]
    try:
        data = base64.b64decode(encoded, validate=False)
    except ValueError:
        data = b""
    text = (
        _read_media(str(part.get("type")), str(source.get("media_type", "")), data)
        if data
        else None
    )
    if text is not None:
        text = text[:MAX_MEDIA_CHARS]
    with _media_lock:
        _media_seen[digest] = text
        while len(_media_seen) > MAX_SESSIONS:
            _media_seen.popitem(last=False)
    return text


_DATA_URL = re.compile(r"data:([^;,]*);base64,(.*)", re.DOTALL)


def _as_media(part: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """An image or document part in Anthropic's shape, whichever wire it came on.

    OpenAI's ``input_image`` and ``input_file`` carry their bytes as a data URL
    (or a bare base64 string); they are read exactly like Claude Code's.
    """
    kind = part.get("type")
    if kind in ("image", "document"):
        return part
    if kind not in ("input_image", "input_file"):
        return None
    raw = part.get("image_url") or part.get("file_data") or ""
    found = _DATA_URL.match(str(raw))
    media_type, data = found.groups() if found else ("", "" if kind == "input_image" else raw)
    if not data:
        return {"type": "image", "source": {"type": "url"}}  # by URL or file id: not here
    if kind == "input_file" and not media_type and str(part.get("filename", "")).endswith(".pdf"):
        media_type = "application/pdf"
    return {
        "type": "document" if kind == "input_file" else "image",
        "source": {"type": "base64", "media_type": media_type, "data": data},
    }


def _unread_media(content: Any) -> int:
    """How many images and documents in a request could not be read."""
    if isinstance(content, list):
        return sum(_unread_media(part) for part in content)
    if isinstance(content, Mapping):
        media = _as_media(content)
        if media is not None:
            return int(_media_text(media) is None)
        return sum(_unread_media(value) for value in content.values())
    return 0


def _text_of(content: Any) -> str:
    """Every piece of text in a content value, however it is nested."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(filter(None, (_text_of(part) for part in content)))
    if isinstance(content, Mapping):
        kind = content.get("type")
        if kind in ("text", "input_text", "output_text", "summary_text"):
            return str(content.get("text", ""))
        if kind == "thinking":
            return str(content.get("thinking", ""))
        media = _as_media(content)
        if media is not None:
            kind = media["type"]
            text = (_media_text(media) or "").strip()
            return f"[{kind}]\n{text}" if text else f"[{kind}]"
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
    system = [_text_of(body.get("system") or "")]
    for message in body.get("messages") or []:
        content = message.get("content")
        if message.get("role") == "system":
            # Claude Code's own instructions, sent mid-conversation. They are
            # instructions, so they belong with the system prompt — classified
            # like everything else, and not mistaken for the user's last word.
            system.append(_text_of(content))
            continue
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
        system="\n\n".join(filter(None, system)),
        transcript=tuple(turns),
        tools=tools,
        max_tokens=int(body.get("max_tokens") or 4096),
    )


# ── OpenAI Responses wire → kernel vocabulary ─────────────────────────────────

_FREEFORM = {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]}
"""A ``custom`` (freeform) tool — Codex's ``apply_patch`` — as a function a
local model can call: its one argument is the text the tool takes."""


def _arguments(item: Mapping[str, Any]) -> dict[str, Any]:
    if "arguments" in item:
        try:
            parsed = json.loads(str(item["arguments"] or "{}"))
        except ValueError:
            return {"raw": str(item["arguments"])}
        return _mapping(parsed)
    if "input" in item:
        return {"input": item["input"]}
    return _mapping(item.get("action"))


def _canonical_responses(body: Mapping[str, Any]) -> CompletionRequest:
    """A Responses API request as the perimeter reads it, like :func:`_canonical`.

    Input items become turns: messages by role, every ``*_call`` an assistant's
    tool call, every ``*_call_output`` its result. Consecutive items of one side
    share a turn, so parallel calls stay together.
    """
    system = [_text_of(body.get("instructions") or "")]
    turns: list[Turn] = []
    called: dict[str, str] = {}
    items = body.get("input")
    if isinstance(items, str):
        items = [{"type": "message", "role": "user", "content": items}]

    def add(role: Literal["user", "assistant"], block: Any) -> None:
        if turns and turns[-1].role == role:
            turns[-1] = Turn(role=role, blocks=(*turns[-1].blocks, block))
        else:
            turns.append(Turn(role=role, blocks=(block,)))

    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("type") or "message")
        call_id = str(item.get("call_id") or item.get("id") or "")
        if kind == "message":
            role = item.get("role")
            text = _text_of(item.get("content") or "")
            if role in ("system", "developer"):
                system.append(text)
            elif text:
                add("assistant" if role == "assistant" else "user", text_block(text))
        elif kind == "reasoning":
            text = _text_of(item.get("summary") or [])
            if text:
                add("assistant", text_block(text))
        elif kind.endswith("_call_output"):
            result = ToolResult(
                call_id=call_id,
                name=called.get(call_id) or "tool",
                content=_text_of(item.get("output") or ""),
            )
            add("user", function_result_block(result))
        elif kind.endswith("_call"):
            name = str(item.get("name") or kind.removesuffix("_call"))
            called[call_id] = name
            call = ToolCall(id=call_id, name=name, arguments=_arguments(item))
            add("assistant", function_call_block(call))
        else:
            text = _text_of(item)  # anything new is still classified, never skipped
            if text:
                add("user", text_block(text))

    tools = tuple(
        ToolSpec(
            name=str(tool.get("name", "")),
            description=str(tool.get("description", "")),
            schema=_FREEFORM if tool.get("type") == "custom" else tool["parameters"],
        )
        for tool in body.get("tools") or []
        # Hosted tools (web search and the like) exist only at OpenAI.
        if tool.get("type") == "custom"
        or (tool.get("type") == "function" and isinstance(tool.get("parameters"), Mapping))
    )
    return CompletionRequest(
        system="\n\n".join(filter(None, system)),
        transcript=tuple(turns),
        tools=tools,
        max_tokens=int(body.get("max_output_tokens") or 4096),
    )


def _response(completion: Completion, model: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """A finished completion as a Responses API ``response`` object."""
    freeform = {t.get("name") for t in body.get("tools") or [] if t.get("type") == "custom"}
    output: list[dict[str, Any]] = []
    text = "".join(completion.text_parts)
    if text:
        output.append(
            {
                "type": "message",
                "id": f"msg_annona_{uuid.uuid4().hex[:20]}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
    for call in completion.tool_calls:
        call_id = call.id or f"call_{uuid.uuid4().hex[:24]}"
        item_id = f"fc_annona_{uuid.uuid4().hex[:20]}"
        if call.name in freeform:
            output.append(
                {
                    "type": "custom_tool_call",
                    "id": item_id,
                    "call_id": call_id,
                    "name": call.name,
                    "input": str(call.arguments.get("input", "")),
                    "status": "completed",
                }
            )
        else:
            output.append(
                {
                    "type": "function_call",
                    "id": item_id,
                    "call_id": call_id,
                    "name": call.name,
                    "arguments": json.dumps(dict(call.arguments)),
                    "status": "completed",
                }
            )
    usage = completion.usage
    tokens_in = usage.input_tokens if usage else 0
    tokens_out = usage.output_tokens if usage else 0
    return {
        "id": f"resp_annona_{uuid.uuid4().hex[:20]}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": output,
        "usage": {
            "input_tokens": tokens_in,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": tokens_out,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": tokens_in + tokens_out,
        },
    }


def _responses_sse(response: dict[str, Any]) -> Iterator[bytes]:
    """A finished response, replayed as the Responses API event stream.

    ponytail: like :func:`_sse`, the local answer is replayed whole once done.
    """

    def event(name: str, data: dict[str, Any]) -> bytes:
        return f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode()

    yield event(
        "response.created", {"response": {**response, "status": "in_progress", "output": []}}
    )
    for index, item in enumerate(response["output"]):
        opened = {**item, "content": [], "status": "in_progress"} if "content" in item else item
        yield event("response.output_item.added", {"output_index": index, "item": opened})
        for part in item.get("content", []):
            yield event(
                "response.output_text.delta",
                {
                    "item_id": item["id"],
                    "output_index": index,
                    "content_index": 0,
                    "delta": part["text"],
                },
            )
        yield event("response.output_item.done", {"output_index": index, "item": item})
    yield event("response.completed", {"response": response})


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


def _usage_in(buffer: bytes, usage: dict[str, int], *, final: bool = False) -> bytes:
    """Fold any token counts in ``buffer`` into ``usage``; return the unfinished line."""
    lines = buffer.split(b"\n")
    rest = b"" if final else lines.pop()
    for line in lines:
        if b'"usage"' not in line:
            continue
        try:
            event = json.loads(line[5:] if line.startswith(b"data:") else line)
        except ValueError:
            continue
        # Anthropic: top level or in the message. OpenAI: in the response.
        nested = event.get("message") or event.get("response") or {}
        found = (
            event.get("usage") or (nested.get("usage") if isinstance(nested, dict) else {}) or {}
        )
        usage.update({k: v for k, v in found.items() if isinstance(v, int) and v})
    return rest


def _metered(answer: httpx.Response, record: Callable[[dict[str, int]], None]) -> Iterator[bytes]:
    """Relay a provider's answer untouched, reading the token counts as they pass.

    The counts are the provider's own, taken from the stream it was already
    sending. Nothing is buffered: each chunk is forwarded before it is read.
    """
    usage: dict[str, int] = {}
    rest = b""
    try:
        for chunk in answer.iter_raw():
            yield chunk
            rest = _usage_in(rest + chunk, usage)
        _usage_in(rest, usage, final=True)
    finally:
        answer.close()
        if usage:
            record(usage)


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


LOCAL_TOOLS = (
    *("Read", "Edit", "Write", "Bash", "Grep", "Glob"),  # Claude Code
    *("shell", "shell_command", "exec_command", "apply_patch"),  # Codex
)
"""What a small model is offered out of a coding agent's toolbox: the tools that
read and change files. The rest — agents, schedulers, web — are a frontier
model's, and their definitions alone outweigh a local context window."""

_FITTED_NOTE = (
    "You are a local model answering inside Claude Code because this material may "
    "not leave the organisation. Answer briefly and precisely. Use a tool only when "
    "the answer needs it."
)


_ENVIRONMENT = re.compile(r"working directory|platform:|today's date", re.IGNORECASE)


def _size(request: CompletionRequest) -> int:
    """Tokens, estimated generously: three characters each."""
    chars = len(request.system) + sum(
        len(block_text(b)) for turn in request.transcript for b in turn.blocks
    )
    chars += sum(len(t.description) + len(json.dumps(t.schema, default=str)) for t in request.tools)
    return chars // 3


def _fit(request: CompletionRequest, window: int) -> CompletionRequest:
    """The request, cut to what a substrate with this context window can read.

    Claude Code writes for a 200k-token model: dozens of tool definitions and
    pages of instructions before the first word of the conversation. Handed to a
    32k model as it is, the conversation is the part that falls off the end.
    So, only when it does not fit, and in this order: the toolbox is reduced to
    :data:`LOCAL_TOOLS` with one-paragraph descriptions; Claude Code's
    instructions give way to a short note; the oldest turns go, whole.

    This runs *after* placement. The class of the request was decided on all of
    it; what is trimmed here is only what the chosen model is shown.
    """
    if not window:
        return request
    reply = min(request.max_tokens, max(window // 4, 512))
    budget = window - reply
    request = replace(request, max_tokens=reply)
    if _size(request) <= budget:
        return request

    tools = tuple(
        replace(tool, description=tool.description.split("\n\n")[0][:400])
        for tool in request.tools
        if tool.name in LOCAL_TOOLS
    )
    # Where it is working is the one thing in Claude Code's instructions a
    # model cannot do without: a file tool given a guessed path writes nowhere.
    where = [
        line.strip()[:300]
        for line in request.system.splitlines()
        if _ENVIRONMENT.search(line) and len(line) < 600
    ][:8]
    request = replace(request, tools=tools, system="\n".join([_FITTED_NOTE, *where]))

    def trimmed(turn: Turn, keep_last: bool) -> Turn:
        # Harness reminders ride in user turns as long text blocks. The last
        # block of the last turn is the question, and is left alone.
        last = len(turn.blocks) - 1 if keep_last else -1
        blocks = tuple(
            text_block(block.content[:1500] + " […]")
            if index != last and isinstance(block, TextBlock) and len(block.content) > 6000
            else block
            for index, block in enumerate(turn.blocks)
        )
        return Turn(role=turn.role, blocks=blocks)

    final = len(request.transcript) - 1
    turns = [trimmed(turn, index == final) for index, turn in enumerate(request.transcript)]
    while len(turns) > 1 and _size(replace(request, transcript=tuple(turns))) > budget:
        turns.pop(0)
        # A transcript cannot open on an assistant turn or on a result whose
        # call was just dropped.
        while len(turns) > 1 and (
            turns[0].role != "user" or isinstance(turns[0].blocks[0], FunctionCallResultBlock)
        ):
            turns.pop(0)
    return replace(request, transcript=tuple(turns))


class _Fitted:
    """A substrate that is shown each request at the size it can read."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.name = getattr(inner, "name", "fitted")

    @property
    def capabilities(self) -> Capabilities:
        capabilities: Capabilities = self._inner.capabilities
        return capabilities

    def complete(self, request: CompletionRequest) -> Completion:
        completion: Completion = self._inner.complete(
            _fit(request, self.capabilities.context_window)
        )
        return completion


class _NoAdapter:
    """Stands where a substrate's adapter could not be built."""

    capabilities = Capabilities()

    def __init__(self, reason: str) -> None:
        self.name = "unavailable"
        self._reason = reason

    def complete(self, request: CompletionRequest) -> Completion:
        raise BackendUnavailableError(self._reason)


# ── The two wires ───────────────────────────────────────────────────────────


def _openai_error(status: int, kind: str, message: str) -> JSONResponse:
    """An error in OpenAI's shape, which is what Codex prints."""
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": kind, "param": None, "code": None}},
    )


def _anthropic_answer(
    completion: Completion, model: str, body: Mapping[str, Any], marks: dict[str, str]
) -> Response:
    message = _message(completion, model)
    if body.get("stream"):
        return StreamingResponse(_sse(message), media_type="text/event-stream", headers=marks)
    return JSONResponse(message, headers=marks)


def _openai_answer(
    completion: Completion, model: str, body: Mapping[str, Any], marks: dict[str, str]
) -> Response:
    response = _response(completion, model, body)
    if body.get("stream"):
        return StreamingResponse(
            _responses_sse(response), media_type="text/event-stream", headers=marks
        )
    return JSONResponse(response, headers=marks)


OPENAI_SESSION_HEADERS = ("session-id", "session_id", "thread-id", "conversation_id")
"""What Codex calls its conversation, across versions. With none of them, the
``prompt_cache_key`` it puts in the body is the same id."""


@dataclass(frozen=True)
class _Wire:
    """One client protocol: how it is read, answered, and forwarded verbatim."""

    kind: str  # the substrate kind the request may cross to byte for byte
    url: str  # where, when that substrate declares no endpoint
    path: str  # appended to the endpoint
    key_env: str  # the daemon's key, when the substrate names none
    key_header: Callable[[str], tuple[str, str]]
    canonical: Callable[[Mapping[str, Any]], CompletionRequest]
    session: Callable[[Request, Mapping[str, Any]], str]
    error: Callable[[int, str, str], JSONResponse]
    answer: Callable[[Completion, str, Mapping[str, Any], dict[str, str]], Response]


ANTHROPIC_WIRE = _Wire(
    kind="anthropic",
    url=ANTHROPIC_API,
    path="/v1/messages",
    key_env="ANTHROPIC_API_KEY",
    key_header=lambda key: ("x-api-key", key),
    canonical=_canonical,
    session=lambda request, _body: request.headers.get(SESSION_HEADER, ""),
    error=_error,
    answer=_anthropic_answer,
)

OPENAI_WIRE = _Wire(
    kind="openai",
    url=OPENAI_API,
    path="/responses",
    key_env="OPENAI_API_KEY",
    key_header=lambda key: ("authorization", f"Bearer {key}"),
    canonical=_canonical_responses,
    session=lambda request, body: next(
        (request.headers[h] for h in OPENAI_SESSION_HEADERS if request.headers.get(h)),
        str(body.get("prompt_cache_key") or ""),
    ),
    error=_openai_error,
    answer=_openai_answer,
)


# ── Routes ────────────────────────────────────────────────────────────────────


def gateway_router(*, transport: httpx.BaseTransport | None = None) -> APIRouter:
    """Build the gateway routes. ``transport`` replaces the network in tests."""
    router = APIRouter(tags=["gateway"])
    upstream = httpx.Client(transport=transport, timeout=httpx.Timeout(600.0, connect=30.0))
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
                backends[substrate.id] = _Fitted(build_backend(substrate))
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
        wire: _Wire,
        substrate: Substrate,
        request: Request,
        raw: bytes,
        policy: Policy,
        subject: Subject,
    ) -> Callable[[], httpx.Response]:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _NOT_FORWARDED}
        for provider in policy.identity.providers:
            headers.pop(provider.email_header.lower(), None)
            headers.pop(provider.groups_header.lower(), None)
        headers["accept-encoding"] = "identity"
        key = os.environ.get(substrate.api_key_env or wire.key_env, "")
        local = request.client is not None and request.client.host in ("127.0.0.1", "::1")
        if key and subject.anonymous and not local:
            # Otherwise the daemon is an open relay for the company's key to
            # anything that can reach the port.
            raise BackendUnavailableError(
                f"substrate {substrate.id!r} is paid for by a company key, which is not "
                "lent to an anonymous caller from the network: set identity.required"
            )
        if key:
            name, value = wire.key_header(key)
            headers[name] = value
        elif any(p.kind == "jwt" for p in policy.identity.providers):
            # The bearer token is the company's, proving who the developer is.
            # Forwarding it would hand a company credential to the provider.
            raise BackendUnavailableError(
                f"substrate {substrate.id!r} has no key of its own, and the caller's "
                "token is an identity token: set api_key_env"
            )
        else:
            # The developer's own login (or key), exactly as sent.
            for name in ("authorization", "x-api-key"):
                if name in request.headers:
                    headers[name] = request.headers[name]
        url = (substrate.endpoint or wire.url).rstrip("/") + wire.path

        def send() -> httpx.Response:
            outbound = upstream.build_request(
                "POST", url, content=raw, headers=headers, params=dict(request.query_params)
            )
            try:
                return upstream.send(outbound, stream=True)
            except httpx.ConnectError:
                # One more try before the substrate is declared down for a
                # minute: nothing was sent, so nothing is sent twice.
                return upstream.send(outbound, stream=True)

        return send

    async def receive(request: Request, wire: _Wire) -> Response:
        raw = await request.body()
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("the body is not an object")
        except ValueError as exc:
            return wire.error(400, "invalid_request_error", f"not a request: {exc}")
        # The decision and the local model are blocking; the event loop is not
        # theirs to hold.
        from starlette.concurrency import run_in_threadpool  # noqa: PLC0415

        return await run_in_threadpool(serve, wire, request, raw, body)

    @router.post("/v1/messages")
    async def messages(request: Request) -> Response:
        return await receive(request, ANTHROPIC_WIRE)

    @router.post("/v1/responses")
    async def responses(request: Request) -> Response:
        """Codex, and any client of OpenAI's Responses API."""
        return await receive(request, OPENAI_WIRE)

    def serve(wire: _Wire, request: Request, raw: bytes, body: dict[str, Any]) -> Response:
        path = policy_path()
        try:
            policy = load_policy(path) if path.exists() else default_policy()
        except PolicyError as exc:
            # A policy that does not load decides nothing, so nothing is served.
            return wire.error(503, "api_error", f"Annona: the policy does not load ({exc})")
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
            return wire.error(401, "authentication_error", f"Annona: {exc}")

        enforcement = perimeter(policy, subject, wire.session(request, body), stamp)
        canonical = wire.canonical(body)
        unread = _unread_media(body.get("messages") or body.get("input"))
        if unread and policy.media.unread is not None:
            # Said to the working set, not to this request alone: the image stays
            # in the transcript, so the session stays where the policy put it.
            enforcement.working_set.observe(
                f"{unread} pasted image(s) or document(s) could not be read",
                policy.media.unread,
            )
        passthroughs: dict[str, _Passthrough] = {}
        backends = dict(enforcement.backends)
        for substrate in enforcement.policy.substrates:
            if substrate.kind.lower() != wire.kind:
                continue
            translated = backends.get(substrate.id)
            try:
                send = sender(wire, substrate, request, raw, enforcement.policy, subject)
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
            return wire.error(
                # 400, not 403: Claude Code prints a 403 as "failed to authenticate",
                # which sends people to check a login that is fine. Codex does
                # not retry a 400 either: it prints it.
                400,
                "invalid_request_error",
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
            started = time.monotonic()

            def record(usage: dict[str, int]) -> None:
                # What it cost, in the provider's own numbers. Cached input is
                # still input: the transcript crossed either way.
                cached = usage.get("cache_read_input_tokens", 0)
                enforcement.ledger.record(
                    "usage",
                    outcome="completed",
                    klass=enforcement.klass,
                    substrate=placed,
                    detail={
                        "model": str(body.get("model", "")),
                        "tokens_in": usage.get("input_tokens", 0)
                        + usage.get("cache_creation_input_tokens", 0)
                        + cached,
                        "tokens_out": usage.get("output_tokens", 0),
                        "tokens_cached": cached,
                        "seconds": round(time.monotonic() - started, 3),
                    },
                )

            return StreamingResponse(
                _metered(answer, record),
                status_code=answer.status_code,
                headers={**relayed, **marks},
            )

        served_by = enforcement.registry.get(placed)
        return wire.answer(completion, served_by.model if served_by else placed, body, marks)

    return router
