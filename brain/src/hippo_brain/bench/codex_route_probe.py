"""Run the installed Codex once against the cohort relay and check where it connects.

This is a local check for the operator before each cohort. It needs a real Codex
executable, so pytest runs it only on request (see tests/test_codex_route_probe.py):

    brain/.venv/bin/python -m hippo_brain.bench.codex_route_probe [--codex PATH]

The probe writes a fake ChatGPT login in a new temporary directory and never reads a
real one. It runs `FixtureRelay` on the OAuth route with the backend sink, as a cohort
does, but points the relay's fixed upstream URL at a loopback server that answers
like the Responses API. Codex runs under a loopback-only sandbox: `sandbox-exec` on
macOS, and on Linux the whole probe runs under `bwrap --unshare-net`. Every HTTP proxy
variable names a loopback listener that refuses and records each request, and Codex
logs each connection that it starts.

The probe passes when the turn completes, every connection that Codex logs or sends
through the proxy is to loopback, the login file keeps its inode and gains no lock
file, no token refresh is requested, and the relay sees only GET /models and exactly
one POST /responses. It prints one JSON object and exits 1 on any failure.

With `--upstream` and `--model`, the probe runs the fixture route of a local cohort
instead, with no login, and makes one real inference request:

    brain/.venv/bin/python -m hippo_brain.bench.codex_route_probe \
        --upstream http://127.0.0.1:PORT/v1/responses --model MODEL --seconds 900

That run passes the same connection, proxy and relay checks, and sends no Authorization
header. It runs on macOS only: on Linux the probe runs in a new network namespace, whose
loopback cannot reach a server on the host's loopback, so `--upstream` is refused there.

Limits: it runs `codex exec`, not the `app-server` of a cohort run, with the same
configuration and feature flags. It adds `-s read-only`, which replaces the run's
permission profile, because the sandbox helper of Codex cannot start inside
`sandbox-exec`. A connection that Codex does not log and that the proxy does not see
is blocked by the sandbox but not reported.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

from hippo_brain.bench import agent_benefit_transport
from hippo_brain.bench.agent_benefit_budget import BudgetPolicy
from hippo_brain.bench.agent_benefit_trial_relay import FixtureRelay, FixtureRoute, login_state

MODEL = "gpt-5.1-codex"
PROMPT = "Reply with the single word hi."
SECONDS = 120
_FLAGS = ["--disable", "apps", "--disable", "multi_agent", "--disable", "plugins"]
_FLAGS += ["--disable", "remote_plugin"]
_LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}
_CONNECTION = re.compile(
    r"(?:starting new connection: |error sending request for url \(|url: \\?\")"
    r"(https?://[^/\s)\"\\]+)"
)
_SANDBOX = """(version 1)
(allow default)
(deny network-outbound)
(allow network-outbound (remote ip "localhost:*"))
(allow network-outbound (remote unix-socket))
"""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _fake_login() -> bytes:
    """A ChatGPT login shape with unsigned fake tokens that expire in 30 days."""
    claims = {
        "email": "probe@example.invalid",
        "exp": int(time.time()) + 30 * 86400,
        "https://api.openai.com/auth": {
            "chatgpt_plan_type": "plus",
            "chatgpt_account_id": "probe-account",
            "chatgpt_user_id": "probe-user",
        },
    }
    jwt = ".".join(
        [_b64(b'{"alg":"none","typ":"JWT"}'), _b64(json.dumps(claims).encode()), _b64(b"probe")]
    )
    now = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")
    tokens = {
        "id_token": jwt,
        "access_token": jwt,
        "refresh_token": "probe-refresh",
        "account_id": "probe-account",
    }
    return json.dumps({"OPENAI_API_KEY": None, "tokens": tokens, "last_refresh": now}).encode()


def _sse(model: str) -> bytes:
    response = {"id": "resp_probe", "status": "completed", "model": model}
    message = {
        "type": "message",
        "role": "assistant",
        "id": "msg_probe",
        "content": [{"type": "output_text", "text": "hi"}],
    }
    usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    events = [
        {"type": "response.created", "response": {"id": "resp_probe"}},
        {"type": "response.output_item.done", "item": message},
        {"type": "response.completed", "response": {**response, "usage": usage}},
    ]
    return b"".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events
    )


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _upstream(seen: list, model: str) -> _Server:
    """The stand-in for chatgpt.com. It records method and path, never a header value."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _answer(self):
            length = int(self.headers.get("content-length") or 0)
            self.rfile.read(min(length, 1 << 20))
            seen.append([self.command, self.path])
            if self.command == "POST" and self.path == "/responses":
                body, status, kind = _sse(model), 200, "text/event-stream"
            else:
                body, status, kind = b"", 404, "text/plain"
            self.send_response(status)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = _answer

    return _Server(("127.0.0.1", 0), Handler)


def _proxy(seen: list) -> socketserver.TCPServer:
    """Every proxy variable names this listener. It records the request line and refuses."""

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            line = self.request.recv(2048).decode("latin-1", "replace").split("\r\n")[0]
            seen.append(" ".join(line.split(" ")[:2]))
            self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    return server


def _template(model: str, *denied_paths: Path) -> bytes:
    denied = "".join(f'{json.dumps(str(path))} = "deny"\n' for path in denied_paths)
    return (
        f"model = {json.dumps(model)}\n"
        'approval_policy = "never"\ndefault_permissions = "trial"\n'
        "[features]\napps = false\nmulti_agent = false\nmulti_agent_v2 = false\n"
        "[agents]\nenabled = false\n"
        f"[permissions.trial.filesystem]\n{denied}"
        "[permissions.trial.network]\nenabled = false\n"
    ).encode()


def _shape(raw: bytes) -> dict:
    """The tool and input item types of a Responses request, for a refused request."""
    try:
        value = json.loads(raw)
    except ValueError:
        return {"request_parse": "invalid_json"}

    def kinds(tools):
        found = []
        for tool in tools if isinstance(tools, list) else []:
            if isinstance(tool, dict):
                found.append(tool.get("type"))
                found += kinds(tool.get("tools"))
        return found

    return {
        "request_tool_types": sorted({str(kind) for kind in kinds(value.get("tools"))}),
        "request_input_types": sorted(
            {str(item.get("type")) for item in value.get("input", []) if isinstance(item, dict)}
        ),
        "request_keys": sorted(value),
    }


def probe(
    codex: str, upstream: str | None = None, model: str = MODEL, seconds: int = SECONDS
) -> dict:
    """Run one probe in a new temporary directory and remove it afterwards.

    With no `upstream`, the probe runs the OAuth route against a stand-in server and a fake
    login. With a loopback `upstream`, such as oMLX at `http://127.0.0.1:PORT/v1/responses`,
    it runs the fixture route with no login, and `model` makes one real inference request.
    """
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="codex-route-probe-")))
    try:
        return _probe(codex, root, upstream, model, seconds)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _probe(codex: str, root: Path, fixture: str | None, model: str, seconds: int) -> dict:
    login, run, home = root / "login", root / "run", root / "home"
    private = run / "request-transport"
    oauth = fixture is None
    for path in (login, run, home, run / "repo", run / "codex-home", private):
        path.mkdir(mode=0o700, parents=True)
    if oauth:
        descriptor = os.open(login / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(_fake_login())
    template = _template(model, private, *([login] if oauth else []))
    (run / "codex-home/config.toml").write_bytes(template)
    upstream_seen, proxy_seen, routes, request_shape = [], [], [], {}
    proxy = _proxy(proxy_seen)
    servers = [proxy] + ([_upstream(upstream_seen, model)] if oauth else [])
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    upstream_url = (
        f"http://127.0.0.1:{servers[1].server_address[1]}/responses" if oauth else fixture
    )
    proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
    if oauth:
        # The relay accepts only its fixed OAuth URL; the probe moves that URL to loopback.
        agent_benefit_transport.OAUTH_RESPONSES_URL = upstream_url
    before = os.lstat(login / "auth.json") if oauth else None
    route = FixtureRoute(
        upstream=upstream_url,
        policy=BudgetPolicy(
            "0" * 64, "0" * 64, model, 1, 100_000, seconds + 60, 50_000, max_run_tokens=100_000
        ),
        mode="chatgpt_oauth" if oauth else "fixture",
        login_home=login if oauth else None,
        login_state=login_state(login) if oauth else None,
    )
    definition = {
        "root": str(run),
        "hashes": {"codex-home/config.toml": hashlib.sha256(template).hexdigest()},
        "required_denials": [str(private), *([str(login)] if oauth else [])],
    }
    native = {}
    probe_seconds = seconds

    def launch(spec, contract, arm, output, seconds, tokens, *, codex_home):
        sandbox = root / "loopback.sb"
        sandbox.write_text(_SANDBOX)
        prefix = ["sandbox-exec", "-f", str(sandbox)] if sys.platform == "darwin" else []
        env = {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(home),
            "CODEX_HOME": str(codex_home),
            "TMPDIR": str(codex_home / "tmp"),
            "LANG": "en_US.UTF-8",
            "RUST_LOG": "info,reqwest=debug,codex_otel=debug,opentelemetry=debug",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        if oauth:
            env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = upstream_url.replace(
                "/responses", "/oauth/token"
            )
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            env[name] = env[name.lower()] = proxy_url
        command = [*prefix, codex, "exec", "--strict-config", *_FLAGS, "--skip-git-repo-check"]
        command += ["--ephemeral", "-s", "read-only", "-C", str(run / "repo"), PROMPT]
        try:
            done = subprocess.run(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=min(seconds, probe_seconds),
            )
            native.update(exit=done.returncode, stdout=done.stdout, stderr=done.stderr)
        except subprocess.TimeoutExpired as error:
            native.update(exit=None, stdout=error.stdout or b"", stderr=error.stderr or b"")
        completed = native["exit"] == 0 and b"hi" in native["stdout"].lower()
        return {"terminal": "completed" if completed else "failed", "cleanup_verified": True}

    output = root / "output"
    output.mkdir(mode=0o700)
    transport = FixtureRelay(route, output, time.monotonic() + seconds + 60, backend_sink=True)

    async def application(scope, receive, send):
        sink = (
            transport.sink_sock is not None
            and scope["server"][1] == transport.sink_sock.getsockname()[1]
        )
        names = {key.lower() for key, _ in scope.get("headers", [])}
        routes.append(
            {
                "listener": "sink" if sink else "relay",
                "method": scope.get("method"),
                "path": scope.get("path"),
                "relay_key": b"x-hippo-request-key" in names,
                "authorization": b"authorization" in names,
            }
        )
        if sink or scope.get("path") != "/responses":
            return await FixtureRelay._application(transport, scope, receive, send)
        body = bytearray()

        async def teed():
            message = await receive()
            body.extend(message.get("body", b""))
            if not message.get("more_body"):
                request_shape.update(_shape(bytes(body)))
            return message

        await FixtureRelay._application(transport, scope, teed, send)

    transport._application = application
    try:
        with transport:
            transport.run(
                launch,
                {"arms": {"probe": definition}},
                None,
                "probe",
                output,
                time.monotonic() + seconds + 30,
                100_000,
            )
            relay = transport.snapshot()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    stderr = native.get("stderr", b"").decode("utf-8", "replace")
    hosts = sorted(
        {match.split("://", 1)[1].rsplit(":", 1)[0] for match in _CONNECTION.findall(stderr)}
    )
    relay_routes = sorted({(r["method"], r["path"]) for r in routes if r["listener"] == "relay"})
    posts = [r for r in routes if r["listener"] == "relay" and r["method"] == "POST"]
    record = transport.arm_records["probe"]
    checks = {
        "turn_completed": record["completed"] is True,
        "only_loopback_connections_logged": set(hosts) <= _LOOPBACK,
        "no_proxy_request": proxy_seen == [],
        "relay_routes_expected": set(relay_routes) <= {("GET", "/models"), ("POST", "/responses")}
        and len(posts) == 1
        and all(r["relay_key"] for r in routes if r["listener"] == "relay"),
        "no_transport_failure": relay["state"]["transport_failure"] is None,
    }
    if oauth:
        after = os.lstat(login / "auth.json")
        assert before is not None
        checks["login_inode_unchanged"] = (before.st_dev, before.st_ino) == (
            after.st_dev,
            after.st_ino,
        )
        checks["login_home_unchanged"] = sorted(os.listdir(login)) == ["auth.json"]
        checks["no_token_refresh"] = all(path != "/oauth/token" for _, path in upstream_seen)
    else:
        checks["no_login_header"] = not any(r["authorization"] for r in routes)
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "codex_exit": native.get("exit"),
        "codex_stdout_tail": native.get("stdout", b"").decode("utf-8", "replace")[-200:],
        "connection_hosts_logged": hosts,
        "proxy_requests": proxy_seen,
        "relay_routes": [r for r in routes if r["listener"] == "relay"],
        "sink_routes": [r for r in routes if r["listener"] == "sink"],
        "upstream_requests": upstream_seen,
        **request_shape,
        "requests_reserved": record.get("requests_reserved"),
        "settled_tokens": record.get("settled_tokens"),
        "failure_type": record.get("failure_type"),
        "budget_reason": record.get("budget_reason"),
        "stderr_tail": stderr[-1500:] if not all(checks.values()) else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--codex", default=shutil.which("codex"))
    parser.add_argument(
        "--upstream", help="fixture route: a loopback Responses URL, such as oMLX /v1/responses"
    )
    parser.add_argument("--model", default=MODEL, help="the model the probe requests")
    parser.add_argument("--seconds", type=int, default=SECONDS, help="Codex time limit")
    args = parser.parse_args(argv)
    if not args.codex:
        parser.error("no codex executable found; pass --codex")
    if sys.platform == "linux" and args.upstream:
        parser.error(
            "--upstream needs macOS: a host loopback upstream is unreachable from the"
            " probe's network namespace"
        )
    if sys.platform == "linux" and os.environ.get("HIPPO_CODEX_PROBE_NETNS") != "1":
        command = ["bwrap", "--dev-bind", "/", "/", "--unshare-net", "--die-with-parent"]
        command += ["--setenv", "HIPPO_CODEX_PROBE_NETNS", "1", sys.executable, "-m", __spec__.name]
        command += ["--codex", args.codex, "--model", args.model, "--seconds", str(args.seconds)]
        command += ["--upstream", args.upstream] if args.upstream else []
        return subprocess.run(command).returncode
    result = probe(os.path.realpath(args.codex), args.upstream, args.model, args.seconds)
    print(json.dumps(result, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
