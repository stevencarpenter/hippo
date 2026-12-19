"""The test bed relay: ResponsesRelay for one run, served in its own container.

The controller writes `policy.json` into the control directory and starts this module in
the relay container. The relay starts the run in its request budget, listens, and then
writes its secret to `secret`, which tells the controller that it is ready. On SIGTERM it
finishes the run with the terminal that the controller wrote to `terminal`, closes the
budget and writes `snapshot.json`. The agent container never mounts this directory.

In the treatment arm the policy also names an embedding model. The relay then forwards
`POST /embeddings` to oMLX for hippo-mcp and counts those calls apart from the model
requests. hippo-mcp sends no credential, so this route takes none: the agent container is
the only other peer on the run network, and it holds the run secret anyway.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import sys
from pathlib import Path

import httpx
import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse

from hippo_brain.bench.agent_benefit_budget import BudgetError, BudgetPolicy
from hippo_brain.bench.agent_benefit_transport import ResponsesRelay

PORT = 8080
TERMINALS = ("completed", "failed", "cancelled")
EMBEDDINGS_UPSTREAM = re.compile(r"http://host\.orb\.internal:[1-9][0-9]{0,4}/v1/embeddings\Z")
EMBEDDING_REQUESTS = 1024
"""The most embedding requests in one run. hippo-mcp sends one for each query."""
EMBEDDING_BYTES = 262_144
EMBEDDING_INPUTS = 16


class Refused(Exception):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.status = status


class Embeddings:
    """Forward an embedding request with one fixed model to oMLX, and count it."""

    def __init__(self, upstream: str, model: str, transport=None, limit=EMBEDDING_REQUESTS):
        if not EMBEDDINGS_UPSTREAM.match(upstream):
            raise ValueError("the embeddings upstream must be the host oMLX embeddings URL")
        if not model:
            raise ValueError("the embeddings route needs a model")
        self.upstream, self.model, self.transport, self.limit = upstream, model, transport, limit
        self.requests = self.refused = self.input_tokens = 0
        self.lock = asyncio.Lock()

    def snapshot(self) -> dict:
        return {
            "model": self.model,
            "requests": self.requests,
            "refused": self.refused,
            "input_tokens": self.input_tokens,
        }

    async def _inputs(self, scope, receive) -> list[str]:
        request = Request(scope, receive)
        if scope["method"] != "POST" or scope.get("query_string"):
            raise Refused("route_forbidden", 405)
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise Refused("unsupported_request_encoding", 415)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > EMBEDDING_BYTES:
                raise Refused("request_size_exceeded", 413)
        try:
            value = json.loads(raw)
        except ValueError:
            raise Refused("invalid_json", 400) from None
        if not isinstance(value, dict) or set(value) - {"model", "input"}:
            raise Refused("unsupported_field", 400)
        if value.get("model") != self.model:
            raise Refused("model_forbidden", 400)
        inputs = value.get("input")
        inputs = [inputs] if isinstance(inputs, str) else inputs
        if (
            not isinstance(inputs, list)
            or not 0 < len(inputs) <= EMBEDDING_INPUTS
            or not all(isinstance(text, str) for text in inputs)
        ):
            raise Refused("invalid_input", 400)
        return inputs

    async def __call__(self, scope, receive, send):
        try:
            async with self.lock:
                inputs = await self._inputs(scope, receive)
                if self.requests >= self.limit:
                    raise Refused("embedding_limit", 429)
                self.requests += 1
                async with httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=60, transport=self.transport
                ) as client:
                    response = await client.post(
                        self.upstream, json={"model": self.model, "input": inputs}
                    )
                if response.status_code != 200:
                    raise Refused("upstream_http_failure", 502)
                data = response.json()
                usage = data.get("usage") if isinstance(data, dict) else None
                tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                self.input_tokens += tokens if type(tokens) is int and tokens > 0 else 0
        except Refused as error:
            self.refused += 1
            await JSONResponse({"error": str(error)}, status_code=error.status)(
                scope, receive, send
            )
            return
        except httpx.HTTPError, ValueError:
            self.refused += 1
            await JSONResponse({"error": "upstream_failure"}, status_code=502)(scope, receive, send)
            return
        await JSONResponse(data)(scope, receive, send)


def router(relay, embeddings: Embeddings | None):
    """Send `/embeddings` to the embeddings route when the run has one, else to the relay."""
    if embeddings is None:
        return relay

    async def app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/embeddings":
            await embeddings(scope, receive, send)
        else:
            await relay(scope, receive, send)

    return app


def write_private(path: Path, text: str) -> None:
    """Write text to a new owner-only file, then rename it into place."""
    partial = path.with_name(path.name + ".partial")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    os.replace(partial, path)


def policy(value: dict) -> BudgetPolicy:
    return BudgetPolicy(
        authorization_hash=value["authorization_hash"],
        bound_evidence_hash=value["bound_evidence_hash"],
        model=value["model"],
        max_runs=1,
        max_tokens=value["max_tokens"],
        max_seconds=value["max_seconds"],
        request_token_bound=value["request_token_bound"],
    )


def terminal(control: Path) -> str:
    """The terminal that the controller wrote, or "failed" when it wrote none."""
    try:
        value = (control / "terminal").read_text().strip()
    except FileNotFoundError:
        return "failed"
    return value if value in TERMINALS else "failed"


class _Server(uvicorn.Server):
    def __init__(self, config, ready):
        super().__init__(config)
        self.ready = ready

    async def startup(self, sockets=None):
        await super().startup(sockets)
        self.ready()

    def handle_exit(self, sig, frame):
        # uvicorn re-raises a captured signal after shutdown, and a SIGTERM then ends the
        # process before main writes the snapshot. Stop without capturing it.
        if self.should_exit and sig == signal.SIGINT:
            self.force_exit = True
        else:
            self.should_exit = True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the test bed relay for one run.")
    parser.add_argument("--control", required=True, type=Path)
    parser.add_argument("--budget", required=True, type=Path)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    value = json.loads((args.control / "policy.json").read_text())
    relay = ResponsesRelay(args.budget, policy(value), value["upstream"], mode="testbed")
    relay.start_run(value["run_id"])
    embeddings = (
        Embeddings(value["embeddings_upstream"], value["embedding_model"])
        if value.get("embedding_model")
        else None
    )
    config = uvicorn.Config(
        router(relay, embeddings),
        host="0.0.0.0",
        port=args.port,
        access_log=False,
        log_level="warning",
        lifespan="off",
    )
    server = _Server(config, lambda: write_private(args.control / "secret", relay.secret))
    try:
        server.run()
    finally:
        try:
            relay.finish_run(value["run_id"], terminal=terminal(args.control))
        except BudgetError:
            pass
        relay.close()
        state = relay.snapshot() | {"embeddings": embeddings and embeddings.snapshot()}
        write_private(args.control / "snapshot.json", json.dumps(state, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
