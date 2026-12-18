"""Private ASGI Responses relay. No listener, credentials or inference start on import.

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


class _Events:
    def __init__(self):
        self.buffer = b""
        self.total = 0
        self.created_id = None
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
            if self.terminal is None or self.done:
                raise TransportError("unexpected_done_marker")
            self.done = True
            self.terminal_wire += frame
            return False
        value = _json(raw)
        kind = value.get("type")
        if (
            not isinstance(kind, str)
            or len(names) > 1
            or (names and names[0] != kind.encode("utf-8"))
        ):
            raise TransportError("event_type_mismatch")
        if self.terminal is not None:
            raise TransportError("event_after_terminal")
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
        if self.buffer.strip() or self.terminal is None:
            raise TransportError("incomplete_stream")
        return self.terminal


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
    ):
        parsed = urlsplit(upstream)
        if mode == "fixture":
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

    def _admit(self, raw):
        fingerprint = hashlib.sha256(raw).hexdigest()
        with self._lock:
            if self._active is not None or fingerprint in self._seen:
                raise TransportError("overlap_or_retried_request")
            number = self._budget.reserve(self._run, fingerprint)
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
                if (
                    scope["method"] != "POST"
                    or scope["path"] != "/responses"
                    or scope.get("query_string")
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
                    # pi sends its provider key, the run secret, as a bearer token.
                    if authorization not in ([], [f"Bearer {self._secret}"]):
                        raise TransportError("unexpected_authorization")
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
                _request(raw, self._model, easy_messages=self._mode == "testbed")
                forwarded = {k: v for k, v in headers.items() if k in _FORWARD_HEADERS}
                if self._mode == "testbed":
                    forwarded.pop("authorization", None)
                forwarded.update(
                    {"content-type": "application/json", "accept-encoding": "identity"}
                )
                number = self._admit(raw)
                self._remaining()
                events = _Events()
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
                terminal = events.finish()
                self._budget.settle(
                    number,
                    model=terminal.get("model"),
                    response_id=terminal.get("id"),
                    usage=terminal.get("usage"),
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
