"""Private ASGI model relay. No listener, credentials or inference start on import.

The relay speaks the wire format of its route in `agent_benefit_routes.ROUTES`: Responses
for the local and fixture routes, Chat Completions for OpenRouter and Messages for Anthropic.
A controller must qualify the upstream request bound, freeze the native-client recipe,
and prevent alternative inference routes. This relay does not establish those facts.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import httpx
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse

from hippo_brain.bench.agent_benefit_budget import BudgetPolicy, RequestBudget
from hippo_brain.bench.agent_benefit_routes import (
    ANTHROPIC_VERSION,
    ROUTES,
    Price,
    Route,
    Usage,
    reservation,
    usd_nanos,
)

OAUTH_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
TESTBED_HOST = "host.orb.internal"
"""The name under which an OrbStack container reaches the host, where oMLX listens."""
MAX_REQUEST_BYTES = 1024 * 1024
MAX_EVENT_BYTES = 2 * 1024 * 1024
MAX_STREAM_BYTES = 64 * 1024 * 1024
_FORWARD_HEADERS = {
    "authorization",
    "chatgpt-account-id",
    "openai-beta",
    "originator",
    "session_id",
    "user-agent",
    "x-codex-turn-metadata",
    "x-codex-turn-state",
}
_FRAME_END = re.compile(rb"\r?\n\r?\n")


class TransportError(RuntimeError):
    """Messages are fixed codes, never upstream content or credential values."""


def valid_credential(value: object) -> bool:
    """A provider key or access token: printable ASCII with no space."""
    return (
        isinstance(value, str)
        and 16 <= len(value) <= 4096
        and all("!" <= character <= "~" for character in value)
    )


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TransportError("duplicate_json_key")
        result[key] = value
    return result


def _constant(_value):
    raise TransportError("nonfinite_json_number")


def _json(raw: bytes) -> dict:
    try:
        result = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
        )
    except (ValueError, UnicodeError, RecursionError) as error:
        raise TransportError("invalid_json") from error
    if not isinstance(result, dict):
        raise TransportError("json_object_required")
    return result


def _local_tools(tools, depth=0):
    if not isinstance(tools, list) or depth > 4:
        raise TransportError("unsupported_tools")
    for tool in tools:
        if not isinstance(tool, dict):
            raise TransportError("unsupported_tools")
        kind = tool.get("type")
        if kind == "namespace":
            _local_tools(tool.get("tools"), depth + 1)
        elif kind not in {"function", "custom"}:
            raise TransportError("server_side_tool_forbidden")


def _text_content(value):
    return isinstance(value, list) and all(
        isinstance(part, dict)
        and part.get("type") in {"input_text", "output_text"}
        and isinstance(part.get("text"), str)
        for part in value
    )


def _easy_message(item) -> bool:
    """A Responses input message with no `type`, as pi sends, whose content is text only."""
    return (
        "type" not in item
        and item.get("role") in {"developer", "system", "user", "assistant"}
        and (isinstance(item.get("content"), str) or _text_content(item.get("content")))
    )


def _request(raw: bytes, model: str, *, easy_messages: bool = False) -> None:
    value = _json(raw)
    if value.get("model") != model or value.get("stream") is not True:
        raise TransportError("request_recipe_changed")
    if value.get("store") is not False or value.get("background", False) is not False:
        raise TransportError("persistent_or_background_request")
    if {"previous_response_id", "conversation", "prompt"} & value.keys():
        raise TransportError("external_context_reference")
    if "context_management" in value:
        raise TransportError("server_side_compaction_forbidden")
    _local_tools(value.get("tools", []))
    inputs = value.get("input")
    if not isinstance(inputs, list):
        raise TransportError("inline_input_required")
    for item in inputs:
        if easy_messages and isinstance(item, dict) and _easy_message(item):
            continue
        if not isinstance(item, dict) or item.get("type") not in {
            "message",
            "function_call",
            "function_call_output",
            "custom_tool_call",
            "custom_tool_call_output",
            "reasoning",
            "additional_tools",
        }:
            raise TransportError("unsupported_input")
        kind = item["type"]
        if kind == "additional_tools":
            _local_tools(item.get("tools"))
        elif kind == "message" and not _text_content(item.get("content")):
            raise TransportError("text_only_input_required")
        elif kind in {"function_call_output", "custom_tool_call_output"}:
            output = item.get("output")
            if not isinstance(output, str) and not _text_content(output):
                raise TransportError("text_only_tool_output_required")


_CHAT_FIELDS = {
    "model",
    "messages",
    "stream",
    "stream_options",
    "store",
    "max_completion_tokens",
    "max_tokens",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "reasoning",
    "provider",
    "temperature",
    "top_p",
}
_MESSAGES_FIELDS = {
    "model",
    "messages",
    "max_tokens",
    "stream",
    "system",
    "tools",
    "tool_choice",
    "thinking",
    "output_config",
    "metadata",
    "temperature",
    "stop_sequences",
}
_MESSAGE_BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use", "tool_result"}


def _output_limit(value, route: Route) -> int:
    if type(value) is not int or not 0 < value <= route.max_output_tokens:
        raise TransportError("output_limit_required")
    return value


def _chat_text(content) -> bool:
    return isinstance(content, str) or (
        isinstance(content, list)
        and all(
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            for part in content
        )
    )


def _chat_request(raw: bytes, route: Route) -> int:
    """Check a Chat Completions request against the route recipe. Returns its output limit."""
    value = _json(raw)
    if not value.keys() <= _CHAT_FIELDS:
        raise TransportError("unsupported_request_field")
    if value.get("model") != route.model or value.get("stream") is not True:
        raise TransportError("request_recipe_changed")
    if value.get("provider") != route.routing_object():
        raise TransportError("provider_routing_changed")
    if value.get("stream_options", {"include_usage": True}) != {"include_usage": True}:
        raise TransportError("request_recipe_changed")
    if value.get("store", False) is not False:
        raise TransportError("persistent_or_background_request")
    limits = [value[key] for key in ("max_completion_tokens", "max_tokens") if key in value]
    if len(limits) != 1:
        raise TransportError("output_limit_required")
    tools = value.get("tools", [])
    if not isinstance(tools, list) or not all(
        isinstance(tool, dict)
        and tool.get("type") == "function"
        and tool.keys() == {"type", "function"}
        for tool in tools
    ):
        raise TransportError("server_side_tool_forbidden")
    messages = value.get("messages")
    if not isinstance(messages, list) or not messages:
        raise TransportError("inline_input_required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {
            "system",
            "developer",
            "user",
            "assistant",
            "tool",
        }:
            raise TransportError("unsupported_input")
        content = message.get("content")
        if not (_chat_text(content) or (content is None and message["role"] == "assistant")):
            raise TransportError("text_only_input_required")
    return _output_limit(limits[0], route)


def _text_blocks(value) -> bool:
    return isinstance(value, str) or (
        isinstance(value, list)
        and all(
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            for block in value
        )
    )


def _messages_request(raw: bytes, route: Route) -> int:
    """Check an Anthropic Messages request against the route recipe. Returns its output
    limit. Server tools, MCP servers, containers, other service tiers and images are
    refused, because each one changes the price or the work outside the relay."""
    value = _json(raw)
    if not value.keys() <= _MESSAGES_FIELDS:
        raise TransportError("unsupported_request_field")
    if value.get("model") != route.model or value.get("stream") is not True:
        raise TransportError("request_recipe_changed")
    tools = value.get("tools", [])
    if not isinstance(tools, list) or not all(
        isinstance(tool, dict) and tool.get("type", "custom") == "custom" for tool in tools
    ):
        raise TransportError("server_side_tool_forbidden")
    if not value.get("output_config", {}).keys() <= {"effort"}:
        raise TransportError("unsupported_request_field")
    if not _text_blocks(value.get("system", "")):
        raise TransportError("text_only_input_required")
    messages = value.get("messages")
    if not isinstance(messages, list) or not messages:
        raise TransportError("inline_input_required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"}:
            raise TransportError("unsupported_input")
        content = message.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list) or not all(
            isinstance(block, dict) and block.get("type") in _MESSAGE_BLOCKS for block in blocks
        ):
            raise TransportError("text_only_input_required")
        for block in blocks:
            if block["type"] == "tool_result" and not _text_blocks(block.get("content", "")):
                raise TransportError("text_only_tool_output_required")
    return _output_limit(value.get("max_tokens"), route)


def _count(value, *, default=None):
    if value is None and default is not None:
        return default
    if type(value) is not int or value < 0:
        raise TransportError("usage_unavailable_or_invalid")
    return value


def _details(usage: dict, field: str, name: str):
    details = usage.get(field)
    if details is None:
        return None
    if not isinstance(details, dict):
        raise TransportError("usage_unavailable_or_invalid")
    value = details.get(name)
    return None if value is None else _count(value)


def chat_usage(usage, *, require_cost: bool) -> Usage:
    """The usage of a Chat Completions response. OpenRouter counts cached input and cache
    writes within prompt_tokens and reasoning within completion_tokens, and reports its
    charge in `cost`, in credits of 1 USD each."""
    if not isinstance(usage, dict):
        raise TransportError("usage_unavailable_or_invalid")
    prompt, completion = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    if _count(usage.get("total_tokens")) != prompt + completion:
        raise TransportError("usage_unavailable_or_invalid")
    cost = usage.get("cost")
    try:
        reported = None if cost is None else usd_nanos(cost, ceiling=True)
        if reported is None and require_cost:
            raise ValueError("missing cost")
        return Usage(
            input=prompt,
            output=completion,
            cache_read=_details(usage, "prompt_tokens_details", "cached_tokens") or 0,
            cache_write_5m=_details(usage, "prompt_tokens_details", "cache_write_tokens") or 0,
            reasoning=_details(usage, "completion_tokens_details", "reasoning_tokens"),
            reported_nanos=reported,
        )
    except ValueError:
        raise TransportError("usage_unavailable_or_invalid") from None


_PRICED_USAGE = {"inference_geo": "global", "service_tier": "standard", "speed": "standard"}
"""The only value of each usage field that the price table prices. Anthropic bills
inference_geo "us" at 1.1 times the table, and another tier or speed at other rates. A
workspace default can set the geography without a request field."""


def messages_usage(usage) -> Usage:
    """The usage of an Anthropic Messages response. input_tokens leaves out the cache reads
    and cache writes, so the input is their sum. Cache writes without the 5-minute and
    1-hour split are priced at the 1-hour rate, which is the higher one. Usage that the
    table does not price is refused, so its reservation counts in full."""
    if not isinstance(usage, dict):
        raise TransportError("usage_unavailable_or_invalid")
    for field, priced in _PRICED_USAGE.items():
        if usage.get(field) not in (None, priced):
            raise TransportError(f"unpriced_{field}")
    uncached, output = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    written = _count(usage.get("cache_creation_input_tokens"), default=0)
    read = _count(usage.get("cache_read_input_tokens"), default=0)
    split = usage.get("cache_creation")
    if split is None:
        short, long = 0, written
    elif isinstance(split, dict):
        short = _count(split.get("ephemeral_5m_input_tokens"), default=0)
        long = _count(split.get("ephemeral_1h_input_tokens"), default=0)
        if short + long != written:
            raise TransportError("usage_unavailable_or_invalid")
    else:
        raise TransportError("usage_unavailable_or_invalid")
    return Usage(
        input=uncached + written + read,
        output=output,
        cache_read=read,
        cache_write_5m=short,
        cache_write_1h=long,
    )


def _identity(value, key):
    found = value.get(key)
    if not isinstance(found, str) or not found:
        raise TransportError("invalid_response_identity")
    return found


def chat_receipt(body: dict, *, require_cost: bool) -> tuple[str, str, Usage]:
    """The model, response id and usage of a complete Chat Completions response."""
    return (
        _identity(body, "model"),
        _identity(body, "id"),
        chat_usage(body.get("usage"), require_cost=require_cost),
    )


def messages_receipt(body: dict) -> tuple[str, str, Usage]:
    """The model, message id and usage of a complete Anthropic Messages response."""
    return _identity(body, "model"), _identity(body, "id"), messages_usage(body.get("usage"))


class _Stream:
    """Server-sent events: frames are checked one at a time and forwarded, except the
    terminal event, which the relay holds until it has settled the receipt."""

    done_marker = False
    """Whether a `data: [DONE]` frame may follow the terminal event."""

    def __init__(self):
        self.buffer = b""
        self.total = 0
        self.terminal = None
        self.terminal_wire = b""
        self.done = False

    def feed(self, chunk):
        self.total += len(chunk)
        if self.total > MAX_STREAM_BYTES:
            raise TransportError("stream_size_exceeded")
        self.buffer += chunk
        while match := _FRAME_END.search(self.buffer):
            frame, self.buffer = self.buffer[: match.end()], self.buffer[match.end() :]
            if len(frame) > MAX_EVENT_BYTES:
                raise TransportError("event_size_exceeded")
            forward = self._frame(frame)
            if forward:
                yield frame
        if len(self.buffer) > MAX_EVENT_BYTES:
            raise TransportError("event_size_exceeded")

    def _frame(self, frame):
        lines = frame.replace(b"\r\n", b"\n").split(b"\n")
        data, names = [], []
        for line in lines:
            field, _, value = line.partition(b":")
            value = value.removeprefix(b" ")
            if field == b"data":
                data.append(value)
            elif field == b"event":
                names.append(value)
            elif field not in {b"", b"id", b"retry"}:
                raise TransportError("unsupported_sse_field")
        if not data:
            return self.terminal is None
        raw = b"\n".join(data)
        if raw == b"[DONE]":
            if not self.done_marker or self.terminal is None or self.done:
                raise TransportError("unexpected_done_marker")
            self.done = True
            self.terminal_wire += frame
            return False
        value = _json(raw)
        if self.terminal is not None:
            raise TransportError("event_after_terminal")
        return self._event(frame, names, value)

    def _event(self, frame, names, value) -> bool:
        raise NotImplementedError

    def _named(self, names, value):
        kind = value.get("type")
        if (
            not isinstance(kind, str)
            or len(names) > 1
            or (names and names[0] != kind.encode("utf-8"))
        ):
            raise TransportError("event_type_mismatch")
        return kind

    def _end(self):
        if self.buffer.strip() or self.terminal is None:
            raise TransportError("incomplete_stream")


class _Events(_Stream):
    """A Responses stream, which ends with `response.completed`."""

    done_marker = True

    def __init__(self):
        super().__init__()
        self.created_id = None

    def _event(self, frame, names, value):
        kind = self._named(names, value)
        if kind in {"error", "response.failed", "response.incomplete"}:
            raise TransportError("upstream_response_failed")
        if kind == "response.created":
            response = value.get("response")
            if self.created_id is not None or not isinstance(response, dict):
                raise TransportError("invalid_response_creation")
            self.created_id = response.get("id")
            if not isinstance(self.created_id, str) or not self.created_id:
                raise TransportError("invalid_response_creation")
        if kind == "response.completed":
            response = value.get("response")
            if (
                not isinstance(response, dict)
                or response.get("status") != "completed"
                or response.get("error") is not None
                or response.get("incomplete_details") is not None
                or self.created_id is not None
                and response.get("id") != self.created_id
            ):
                raise TransportError("invalid_terminal_response")
            self.terminal = response
            self.terminal_wire = frame
            return False
        return True

    def finish(self):
        self._end()
        return self.terminal


class _ChatEvents(_Stream):
    """A Chat Completions stream. The usage chunk is the terminal, and `[DONE]` must
    follow it. OpenRouter sends usage once, in the last chunk before `[DONE]`."""

    done_marker = True

    def __init__(self, route: Route):
        super().__init__()
        self.route = route
        self.identity = None

    def _event(self, frame, names, value):
        if names:
            raise TransportError("event_type_mismatch")
        if "error" in value:
            raise TransportError("upstream_response_failed")
        identity = (_identity(value, "id"), _identity(value, "model"))
        if self.identity not in (None, identity):
            raise TransportError("invalid_response_identity")
        self.identity = identity
        choices = value.get("choices")
        if not isinstance(choices, list) or any(
            not isinstance(choice, dict) or choice.get("finish_reason") == "error"
            for choice in choices
        ):
            raise TransportError("upstream_response_failed")
        if value.get("usage") is None:
            return True
        self.terminal = value
        self.terminal_wire = frame
        return False

    def finish(self) -> tuple[str, str, Usage]:
        self._end()
        if not self.done:
            raise TransportError("incomplete_stream")
        return chat_receipt(self.terminal, require_cost=self.route.reports_cost)


class _MessageEvents(_Stream):
    """An Anthropic Messages stream: `message_start` holds the input usage, each
    `message_delta` holds the usage so far, and `message_stop` is the terminal."""

    def __init__(self, route: Route):
        super().__init__()
        self.route = route
        self.message = None
        self.usage = None
        self.delta = False

    def _event(self, frame, names, value):
        kind = self._named(names, value)
        if not names:
            raise TransportError("event_type_mismatch")
        if kind == "error":
            raise TransportError("upstream_response_failed")
        if kind == "message_start":
            message = value.get("message")
            if self.message is not None or not isinstance(message, dict):
                raise TransportError("invalid_response_creation")
            _identity(message, "id")
            _identity(message, "model")
            if not isinstance(message.get("usage"), dict):
                raise TransportError("usage_unavailable_or_invalid")
            self.message = message
            self.usage = dict(message["usage"])
            return True
        if self.message is None:
            raise TransportError("invalid_response_creation")
        if kind == "message_delta":
            usage = value.get("usage")
            if not isinstance(usage, dict):
                raise TransportError("usage_unavailable_or_invalid")
            # The counts in message_delta are cumulative, so the latest value of each wins.
            self.usage |= {key: count for key, count in usage.items() if count is not None}
            self.delta = True
            return True
        if kind == "message_stop":
            if not self.delta:
                raise TransportError("usage_unavailable_or_invalid")
            self.terminal = value
            self.terminal_wire = frame
            return False
        return True

    def finish(self) -> tuple[str, str, Usage]:
        self._end()
        return messages_receipt(self.message | {"usage": self.usage})


class ResponsesRelay:
    """One native run at a time; all admitted HTTP requests share one durable budget.

    The owner must bind this ASGI application to loopback, disable access logging,
    protect its secret from tools, and close it when the owned native client exits.
    HTTP errors, redirects, missing usage and disconnects before settlement stop admission.
    An authenticated GET of /models, which Codex sends at startup, gets 404 and touches
    neither the budget nor upstream. Codex then uses its default model metadata.
    """

    def __init__(
        self,
        root: Path,
        policy: BudgetPolicy,
        upstream: str,
        *,
        mode: str,
        transport: httpx.AsyncBaseTransport | None = None,
        route: str = "local",
        credential: str | None = None,
        price: Price | None = None,
        credential_auth: str | None = None,
    ):
        if route not in ROUTES:
            raise ValueError("unknown route")
        self._route = ROUTES[route]
        parsed = urlsplit(upstream)
        if self._route.paid:
            if mode != "testbed" or upstream != self._route.upstream:
                raise ValueError("a paid route takes only its own upstream URL")
            if policy.model != self._route.model or not policy.priced:
                raise ValueError("a paid route needs its pinned model and a spend cap")
            if not isinstance(price, Price) or not valid_credential(credential):
                raise ValueError("a paid route needs its price and a credential")
            credential_auth = credential_auth or self._route.credentials[0].auth
            if credential_auth not in {c.auth for c in self._route.credentials}:
                raise ValueError("the route takes no such credential header")
        elif credential is not None or price is not None or policy.priced:
            raise ValueError("the local route takes no credential, price or spend cap")
        elif mode == "fixture":
            if not (
                parsed.scheme == "http"
                and parsed.hostname == "127.0.0.1"
                and parsed.port
                and parsed.path in ("/responses", "/v1/responses")
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
            ):
                raise ValueError("fixture upstream must be a numeric loopback Responses URL")
        elif mode == "testbed":
            if not (
                parsed.scheme == "http"
                and parsed.hostname == TESTBED_HOST
                and parsed.port
                and parsed.path == "/v1/responses"
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
            ):
                raise ValueError("testbed upstream must be the host oMLX Responses URL")
        elif mode != "chatgpt_oauth" or upstream != OAUTH_RESPONSES_URL or transport is not None:
            raise ValueError("unsupported upstream route")
        self._last_clock = monotonic()
        if not math.isfinite(self._last_clock):
            raise ValueError("invalid monotonic clock")
        self._deadline = self._last_clock + policy.max_seconds
        self._budget = RequestBudget(root, policy)
        self._model, self._upstream, self._mode = policy.model, upstream, mode
        self._transport = transport
        self._credential, self._price = credential, price
        self._credential_auth = credential_auth
        self._secret = secrets.token_hex(32)
        self._lock = threading.Lock()
        self._run = None
        self._active = None
        self._seen = set()
        self._failure = None

    @property
    def secret(self):
        """For private native-client configuration only. Do not log or archive this value."""
        return self._secret

    def start_run(self, run_id):
        with self._lock:
            self._budget.start_run(run_id)
            self._run = run_id
            self._seen.clear()

    def finish_run(self, run_id, *, terminal):
        with self._lock:
            self._budget.finish_run(run_id, terminal=terminal)
            self._run = None

    def close(self):
        self._budget.close()

    def snapshot(self):
        return {
            **self._budget.snapshot(),
            "transport_mode": self._mode,
            "route": self._route.name,
            "upstream": self._upstream,
            "transport_failure": self._failure,
        }

    def _remaining(self):
        now = monotonic()
        if not math.isfinite(now) or now < self._last_clock:
            raise TransportError("transport_clock_invalid")
        self._last_clock = now
        remaining = self._deadline - now
        if remaining <= 0:
            raise TransportError("transport_deadline")
        return remaining

    def _abort(self, code):
        self._failure = self._failure or code
        self._budget.close()

    def _admit(self, raw, usd=None):
        fingerprint = hashlib.sha256(raw).hexdigest()
        with self._lock:
            if self._active is not None or fingerprint in self._seen:
                raise TransportError("overlap_or_retried_request")
            number = self._budget.reserve(self._run, fingerprint, usd)
            self._seen.add(fingerprint)
            self._active = number
            return number

    def _release(self, number):
        with self._lock:
            if self._active == number:
                self._active = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self._handle(scope, receive, send)
        queue = asyncio.Queue(maxsize=1)

        async def receive_until_disconnect():
            while True:
                message = await receive()
                await queue.put(message)
                if message["type"] == "http.disconnect":
                    return

        receiving = asyncio.create_task(receive_until_disconnect())
        handling = asyncio.create_task(self._handle(scope, queue.get, send))
        try:
            done, _ = await asyncio.wait({receiving, handling}, return_when=asyncio.FIRST_COMPLETED)
            if handling in done:
                await handling
            else:
                keys = Headers(scope=scope).getlist("x-hippo-request-key")
                if len(keys) == 1 and hmac.compare_digest(keys[0].encode(), self._secret.encode()):
                    self._abort("client_disconnected")
                await receiving
        finally:
            for task in (handling, receiving):
                if not task.done():
                    task.cancel()
            await asyncio.gather(handling, receiving, return_exceptions=True)

    async def _handle(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            raise RuntimeError("Responses relay supports only HTTP scopes")
        headers = Headers(scope=scope)
        keys = headers.getlist("x-hippo-request-key")
        authenticated = len(keys) == 1 and hmac.compare_digest(
            keys[0].encode(), self._secret.encode()
        )
        if scope["type"] == "websocket":
            if authenticated:
                self._abort("websocket_forbidden")
            async with asyncio.timeout(self._remaining()):
                await send({"type": "websocket.close", "code": 1008})
            return
        if not authenticated:
            async with asyncio.timeout(self._remaining()):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        if scope["method"] == "GET" and scope["path"] == "/models":
            async with asyncio.timeout(self._remaining()):
                await JSONResponse({"error": "not_found"}, status_code=404)(scope, receive, send)
            return
        started = False
        number = None
        settled = False
        try:
            async with asyncio.timeout(self._remaining()):
                route = self._route
                query = scope.get("query_string")
                if (
                    scope["method"] != "POST"
                    or scope["path"] != route.path
                    or (query and not (route.wire == "messages" and query == b"beta=true"))
                ):
                    raise TransportError("route_forbidden")
                if headers.getlist("content-type") != ["application/json"] or (
                    headers.get("content-encoding", "identity") != "identity"
                ):
                    raise TransportError("unsupported_request_encoding")
                authorization = headers.getlist("authorization")
                if self._mode == "fixture":
                    if authorization not in ([], ["Bearer fixture-only-token"]):
                        raise TransportError("real_credentials_forbidden_in_fixture")
                elif self._mode == "testbed":
                    # pi sends its provider key, the run secret, as a bearer token or, for
                    # Anthropic, as x-api-key. The relay never forwards either header.
                    if authorization not in ([], [f"Bearer {self._secret}"]) or headers.getlist(
                        "x-api-key"
                    ) not in ([], [self._secret]):
                        raise TransportError("unexpected_authorization")
                    if headers.getlist("anthropic-version") not in ([], [ANTHROPIC_VERSION]):
                        raise TransportError("unexpected_api_version")
                    if "anthropic-beta" in headers:
                        raise TransportError("beta_header_forbidden")
                elif (
                    len(authorization) != 1
                    or not authorization[0].startswith("Bearer ")
                    or not authorization[0][7:].strip()
                ):
                    raise TransportError("oauth_header_required")
                raw = bytearray()
                async for chunk in Request(scope, receive).stream():
                    raw.extend(chunk)
                    if len(raw) > MAX_REQUEST_BYTES:
                        raise TransportError("request_size_exceeded")
                raw = bytes(raw)
                usd = None
                if route.wire == "responses":
                    _request(raw, self._model, easy_messages=self._mode == "testbed")
                    forwarded = {k: v for k, v in headers.items() if k in _FORWARD_HEADERS}
                    if self._mode == "testbed":
                        forwarded.pop("authorization", None)
                    events = _Events()
                else:
                    check = _chat_request if route.wire == "chat_completions" else _messages_request
                    usd = reservation(self._price, len(raw), check(raw, route))
                    forwarded = route.upstream_headers(self._credential, self._credential_auth)
                    events = (
                        _ChatEvents(route)
                        if route.wire == "chat_completions"
                        else _MessageEvents(route)
                    )
                forwarded.update(
                    {"content-type": "application/json", "accept-encoding": "identity"}
                )
                number = self._admit(raw, usd)
                self._remaining()
                async with httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=None,
                    transport=self._transport,
                ) as client:
                    async with client.stream(
                        "POST", self._upstream, content=raw, headers=forwarded
                    ) as response:
                        if response.status_code != 200:
                            raise TransportError("upstream_http_failure")
                        if (
                            response.headers.get("content-type", "").split(";")[0].strip()
                            != "text/event-stream"
                            or response.headers.get("content-encoding", "identity") != "identity"
                        ):
                            raise TransportError("unsupported_response_encoding")
                        await send(
                            {
                                "type": "http.response.start",
                                "status": 200,
                                "headers": [
                                    (b"content-type", b"text/event-stream"),
                                    (b"cache-control", b"no-store"),
                                ]
                                + [
                                    (key.lower(), value)
                                    for key, value in response.headers.raw
                                    if key.lower() in {b"x-request-id", b"x-codex-turn-state"}
                                ],
                            }
                        )
                        started = True
                        async for chunk in response.aiter_raw():
                            self._remaining()
                            for frame in events.feed(chunk):
                                await send(
                                    {"type": "http.response.body", "body": frame, "more_body": True}
                                )
                if route.wire == "responses":
                    terminal = events.finish()
                    self._budget.settle(
                        number,
                        model=terminal.get("model"),
                        response_id=terminal.get("id"),
                        usage=terminal.get("usage"),
                    )
                else:
                    model, response_id, used = events.finish()
                    table = used.cost(self._price)
                    reported = used.reported_nanos
                    self._budget.settle(
                        number,
                        model=model,
                        response_id=response_id,
                        usage=used.receipt(),
                        cost={
                            "usd_nanos": reported if route.reports_cost else table,
                            "table_usd_nanos": table,
                            "reported_usd_nanos": reported,
                        },
                    )
                settled = True
                self._remaining()
                self._release(number)
                await send(
                    {"type": "http.response.body", "body": events.terminal_wire, "more_body": False}
                )
        except Exception as error:
            code = (
                str(error)
                if isinstance(error, TransportError)
                else (
                    "transport_deadline" if isinstance(error, TimeoutError) else "transport_failed"
                )
            )
            self._abort(code)
            async with asyncio.timeout(self._remaining()):
                if not started:
                    await JSONResponse({"error": code}, status_code=502)(scope, receive, send)
                else:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            if number is not None:
                if not settled:
                    self._abort("unsettled_transport")
                self._release(number)
