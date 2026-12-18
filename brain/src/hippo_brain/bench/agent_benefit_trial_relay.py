"""Opt-in request-transport preparation for the existing trial runner.

The guided pair accepts only the fixture route and runs the contract model. A cohort also
accepts the ChatGPT OAuth route, where the native client sends its own login and this module
never opens it. A cohort route declares its own model.
Declarations and hashes do not qualify upstream bounds or grant execution permission.
Import and validation do not start a listener, client or inference request.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
import tomllib

import uvicorn

from hippo_brain.bench.agent_benefit_budget import BudgetPolicy
from hippo_brain.bench.agent_benefit_inputs import read_beneath
from hippo_brain.bench.agent_benefit_recipes import GUIDED
from hippo_brain.bench.agent_benefit_study import CohortBudget
from hippo_brain.bench.agent_benefit_transport import OAUTH_RESPONSES_URL, ResponsesRelay
from hippo_brain.decision_capture import external_path
from hippo_brain.jev import digest

ERROR = "invalid trial request transport"
MAX_CONFIG_BYTES = 65_536
MAX_SINK_BODY_BYTES = 65_536
_UPSTREAM = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/(v1/)?responses\Z")
_FIELDS = {"version", "mode", "upstream", "request_token_bound", "bound_evidence_hash"}
TRANSPORT_VERSIONS = {
    "fixture": "fixture-request-transport-v1",
    "chatgpt_oauth": "chatgpt-oauth-request-transport-v1",
}
# Provider id, display name and whether the native client sends its own OpenAI login.
_PROVIDERS = {
    "fixture": ("hippo_budget_fixture", "Hippo fixture transport", False),
    "chatgpt_oauth": ("hippo_budget_oauth", "Hippo ChatGPT OAuth transport", True),
}


@dataclass(frozen=True)
class FixtureRoute:
    upstream: str
    policy: BudgetPolicy
    mode: str = "fixture"
    login_home: Path | None = None
    login_state: tuple[int, ...] | None = None


class LoginChanged(RuntimeError):
    """The OAuth login no longer has its admitted view when the native client would start."""


def _config_bytes(root: Path, relative: str, limit: int) -> bytes | None:
    """The bytes of `relative` beneath `root` through `read_beneath`, if it holds at most
    `limit` bytes."""
    raw = read_beneath(root, relative, lambda stream: stream.read(limit + 1))
    return raw if raw is not None and len(raw) <= limit else None


def _template(definition: dict) -> tuple[Path, bytes, dict]:
    root = external_path(definition["root"])
    raw = _config_bytes(root, "codex-home/config.toml", MAX_CONFIG_BYTES)
    if (
        raw is None
        or hashlib.sha256(raw).hexdigest() != definition["hashes"]["codex-home/config.toml"]
    ):
        raise ValueError(ERROR)
    config = tomllib.loads(raw.decode("utf-8"))
    if "model_provider" in config or "model_providers" in config:
        raise ValueError(ERROR)
    return root, raw, config


def _private_root(root: Path, definition: dict, config: dict) -> Path:
    private = root / "request-transport"
    metadata = private.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
        or str(private) not in definition["required_denials"]
        or config["permissions"]["trial"]["filesystem"].get(str(private)) != "deny"
    ):
        raise ValueError(ERROR)
    return private


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_dev, status.st_ino


def _inside(path: Path, home: Path) -> bool:
    """Whether `path` is `home` or lies in it, by the device and inode of each parent.

    Both the named parents and the resolved parents count, so another spelling of
    `home` (letter case, Unicode form, a link) does not hide it.
    """
    real = Path(os.path.realpath(path))
    chain = {_identity(parent) for parent in (path, *path.parents, real, *real.parents)}
    return _identity(home) in chain - {None}


def login_state(home: Path) -> tuple[int, ...]:
    """The lstat view of `home` and of `home`/auth.json. The file is never opened.

    For each: file type, device, inode, owner and permission bits. Then the link count of
    the login file.
    """
    view = []
    for path in (home, home / "auth.json"):
        status = path.lstat()
        view += [
            stat.S_IFMT(status.st_mode),
            status.st_dev,
            status.st_ino,
            status.st_uid,
            stat.S_IMODE(status.st_mode),
        ]
    return (*view, status.st_nlink)


def _valid_login(home: Path, state: tuple[int, ...]) -> bool:
    """An owner-private directory at its canonical path that holds a regular login file
    with one link, owned by this user, readable by its owner, with no group or other bits.

    One link means no other path, such as Git metadata in a run, can reach the file.
    """
    owner = os.getuid()
    return bool(
        os.path.realpath(home) == str(home)
        and state[0] == stat.S_IFDIR
        and state[3] == owner
        and not state[4] & 0o077
        and state[5] == stat.S_IFREG
        and state[8] == owner
        and not state[9] & 0o077
        and state[9] & stat.S_IRUSR
        and state[10] == 1
    )


def _login(value: object) -> tuple[Path, tuple[int, ...]]:
    """The Codex home of the operator's login and its `login_state`, if `_valid_login`."""
    if not isinstance(value, str) or not os.path.isabs(value) or os.path.normpath(value) != value:
        raise ValueError(ERROR)
    home = Path(value)
    state = login_state(home)
    if not _valid_login(home, state):
        raise ValueError(ERROR)
    return home, state


def login_identities(state: tuple[int, ...] | None) -> frozenset[tuple[int, int]]:
    """The device and inode of the login home and of the login file in a `login_state`."""
    return frozenset() if state is None else frozenset({state[1:3], state[6:8]})


def login_unchanged(route: FixtureRoute) -> bool:
    """Whether the login home and file keep their admitted, still valid, lstat view."""
    if route.login_home is None:
        return True
    try:
        state = login_state(route.login_home)
    except OSError:
        return False
    return state == route.login_state and _valid_login(route.login_home, state)


def refuse_login_references(spec: dict) -> tuple[int, ...] | None:
    """Return the `login_state` of an OAuth spec, or None for another route.

    Admission calls this before it reads any input. The one-link rule of `_valid_login`
    keeps every path from reaching the login file by a hard link. This also refuses a spec
    whose Codex executable, `external_hashes` key or frozen arm input is in the login home
    or is the login file, by device and inode. It reads only metadata.
    """
    value = spec.get("request_transport") if isinstance(spec, dict) else None
    if type(value) is not dict or value.get("mode") != "chatgpt_oauth":
        return None
    try:
        home, state = _login(value.get("login_home"))
    except OSError, ValueError, TypeError:
        raise ValueError(ERROR) from None
    external = spec.get("external_hashes", {})
    if not isinstance(external, dict):
        raise ValueError(ERROR)
    named = [spec.get("codex"), *external]
    arms = spec.get("arms")
    for definition in arms.values() if isinstance(arms, dict) else ():
        if isinstance(definition, dict) and isinstance(definition.get("root"), str):
            hashes = definition.get("hashes")
            named += [
                os.path.join(definition["root"], name)
                for name in (hashes if isinstance(hashes, dict) else ())
                if isinstance(name, str)
            ]
    for path in (Path(name) for name in named if isinstance(name, str)):
        if _inside(path, home) or _identity(path) == state[6:8]:
            raise ValueError(ERROR)
    return state


def validate_fixture_transport(
    spec: dict, contract: dict, cohort: CohortBudget | None = None
) -> FixtureRoute | None:
    """Validate an optional request-transport declaration before any reservation.

    A cohort route takes its limits, including the per-run token cap, from `cohort`, and
    its model from its own required `model` field. A guided route has no `model` field and
    runs the contract model. Only a cohort accepts a `/v1/responses` loopback upstream and
    the ChatGPT OAuth route. Its `login_home` must be denied to every run, as the private
    root is.

    The private-root denial is a configuration claim, not an executed boundary test.
    The bound identity is caller-supplied, not authenticated provider evidence.
    """
    if "request_transport" not in spec:
        return None
    try:
        value = spec["request_transport"]
        if type(value) is not dict or value.get("mode") not in TRANSPORT_VERSIONS:
            raise ValueError(ERROR)
        mode = value["mode"]
        oauth = mode == "chatgpt_oauth"
        fields = _FIELDS | ({"login_home"} if oauth else set())
        if (
            set(value) != (fields if cohort is None else fields | {"model"})
            or value["version"] != TRANSPORT_VERSIONS[mode]
            or not isinstance(value["upstream"], str)
            or (cohort is None and (oauth or set(spec["arms"]) != set(GUIDED)))
        ):
            raise ValueError(ERROR)
        if oauth:
            if value["upstream"] != OAUTH_RESPONSES_URL:
                raise ValueError(ERROR)
        else:
            match = _UPSTREAM.fullmatch(value["upstream"])
            if match is None or int(match[1]) > 65_535 or (cohort is None and match[2]):
                raise ValueError(ERROR)
        if cohort is None:
            budget = contract["budgets"]["diagnostic"]
            policy = BudgetPolicy(
                authorization_hash=digest(contract),
                bound_evidence_hash=value["bound_evidence_hash"],
                model=contract["model"],
                max_runs=budget["max_runs"],
                max_tokens=budget["max_total_tokens"],
                max_seconds=budget["total_seconds"],
                request_token_bound=value["request_token_bound"],
            )
        else:
            policy = BudgetPolicy(
                authorization_hash=digest(asdict(cohort)),
                bound_evidence_hash=value["bound_evidence_hash"],
                model=value["model"],
                max_runs=cohort.max_runs,
                max_tokens=cohort.max_total_tokens,
                max_seconds=cohort.total_seconds,
                request_token_bound=value["request_token_bound"],
                max_run_tokens=cohort.per_run_tokens,
            )
        templates = [(definition, *_template(definition)) for definition in spec["arms"].values()]
        login, state = _login(value["login_home"]) if oauth else (None, None)
        for definition, root, _, config in templates:
            if login is not None and (_inside(root, login) or _inside(login, root)):
                raise ValueError(ERROR)
            _private_root(root, definition, config)
            if login is not None and (
                str(login) not in definition["required_denials"]
                or config["permissions"]["trial"]["filesystem"].get(str(login)) != "deny"
            ):
                raise ValueError(ERROR)
        return FixtureRoute(
            upstream=value["upstream"],
            policy=policy,
            mode=mode,
            login_home=login,
            login_state=state,
        )
    except OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError:
        raise ValueError(ERROR) from None


class _ReadyServer(uvicorn.Server):
    def __init__(self, config, ready):
        super().__init__(config)
        self.ready = ready

    async def startup(self, sockets=None):
        await super().startup(sockets)
        self.ready.set()


def _configuration(
    raw: bytes,
    config: dict,
    url: str,
    secret: str,
    mode: str,
    backend: str | None = None,
    repo: Path | None = None,
) -> bytes:
    """The private Codex configuration: the template plus the relay provider.

    With `backend`, Codex also sends its ChatGPT backend calls to that URL, sends no
    analytics and offers the model no web search tool, which the relay refuses.

    With `repo`, the configuration marks that repo trusted. Codex 0.178.0 appends this
    entry to the configuration of a thread whose repo is not yet trusted, and the relay
    refuses a run whose configuration changed, so the entry must be present at launch.
    """
    identity, name, login = _PROVIDERS[mode]
    provider = {
        "name": name,
        "base_url": url,
        "wire_api": "responses",
        "requires_openai_auth": login,
        "request_max_retries": 0,
        "stream_max_retries": 0,
        "http_headers": {"x-hippo-request-key": secret},
    }
    text = f"model_provider = {json.dumps(identity)}\n"
    if backend is not None:
        text += f'chatgpt_base_url = {json.dumps(backend)}\nweb_search = "disabled"\n'
    text += raw.decode("utf-8")
    text += f"\n[model_providers.{identity}]\n"
    for key, value in provider.items():
        if key != "http_headers":
            text += f"{key} = {json.dumps(value)}\n"
    text += 'http_headers = { "x-hippo-request-key" = ' + json.dumps(secret) + " }\n"
    expected = {
        **config,
        "model_provider": identity,
        "model_providers": {identity: provider},
    }
    if backend is not None:
        text += "\n[analytics]\nenabled = false\n"
        expected.update(
            chatgpt_base_url=backend, web_search="disabled", analytics={"enabled": False}
        )
    if repo is not None:
        text += f'\n[projects.{json.dumps(str(repo))}]\ntrust_level = "trusted"\n'
        expected["projects"] = {str(repo): {"trust_level": "trusted"}}
    if tomllib.loads(text) != expected:
        raise ValueError(ERROR)
    return text.encode("utf-8")


class FixtureRelay:
    """Own one loopback listener and one request ledger for an already-reserved pair or cohort.

    Only the native Responses route is covered. A loopback upstream can itself
    forward elsewhere or perform inference; this class does not qualify it. On the OAuth
    route each private Codex home gets a symbolic link to the login file. The link is
    created by path, and this class never opens the file.

    With `backend_sink`, a second loopback listener of the same server takes the
    ChatGPT backend calls of Codex, which carry its login but not the relay key. It
    answers 404 to every request and forwards nothing. It never answers 401, because
    Codex refreshes its login after a 401 and a refresh replaces the login file.
    """

    def __init__(
        self, route: FixtureRoute, output: Path, deadline: float, *, backend_sink: bool = False
    ):
        self.route, self.output, self.deadline = route, output, deadline
        self.backend_sink = backend_sink
        self.sink_sock = None
        self.sink_requests = 0
        self.relay = self.server = self.sock = self.thread = self.loop = None
        self.task = None
        self.ready = threading.Event()
        self.condition = threading.Condition()
        self.active = 0
        self.pending = 0
        self.error = None
        self.started = False
        self.cleanup_verified = False
        self.arm_records = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    async def _application(self, scope, receive, send):
        with self.condition:
            self.active += 1
        try:
            if self.sink_sock is not None and scope["server"][1] == self._port(self.sink_sock):
                await self._sink(scope, receive, send)
            else:
                await self.relay(scope, receive, send)
        except BaseException as error:
            self.error = self.error or type(error).__name__
            raise
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()

    @staticmethod
    def _port(sock):
        return sock.getsockname()[1]

    async def _sink(self, scope, receive, send):
        """404 for every request, after at most `MAX_SINK_BODY_BYTES` of its body.

        It keeps only a count, never a path or a header value.
        """
        self.sink_requests += 1
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        read = 0
        while read <= MAX_SINK_BODY_BYTES:
            message = await receive()
            if message["type"] != "http.request":
                break
            read += len(message.get("body", b""))
            if not message.get("more_body"):
                break
        await send(
            {"type": "http.response.start", "status": 404, "headers": [(b"content-length", b"0")]}
        )
        await send({"type": "http.response.body", "body": b""})

    @staticmethod
    def _listener():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        sock.setblocking(False)
        return sock

    async def _serve(self):
        self.task = asyncio.current_task()
        try:
            await self.server.serve(sockets=[s for s in (self.sock, self.sink_sock) if s])
        finally:
            pending = {task for task in asyncio.all_tasks() if task is not self.task}
            for task in pending:
                task.cancel()
            if pending:
                _, pending = await asyncio.wait(pending, timeout=1)
            self.pending = len(pending)

    def _worker(self):
        self.loop = asyncio.new_event_loop()
        try:
            self.loop.run_until_complete(self._serve())
        except BaseException as error:
            self.error = self.error or type(error).__name__
        finally:
            self.loop.close()
            self.ready.set()

    def _start(self):
        if self.started:
            if self.error or self.server.should_exit or not self.thread.is_alive():
                raise RuntimeError("fixture listener is unavailable")
            return
        remaining = int(self.deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("insufficient fixture transport time")
        policy = replace(
            self.route.policy, max_seconds=min(remaining, self.route.policy.max_seconds)
        )
        self.relay = ResponsesRelay(
            self.output / "request-budget", policy, self.route.upstream, mode=self.route.mode
        )
        self.sock = self._listener()
        if self.backend_sink:
            self.sink_sock = self._listener()
        self.server = _ReadyServer(
            uvicorn.Config(
                self._application,
                host="127.0.0.1",
                port=0,
                loop="asyncio",
                http="h11",
                interface="asgi3",
                ws="none",
                lifespan="off",
                access_log=False,
                log_config=None,
                log_level="critical",
                timeout_keep_alive=1,
                timeout_graceful_shutdown=1,
            ),
            self.ready,
        )
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()
        if (
            not self.ready.wait(max(0, min(5, self.deadline - time.monotonic())))
            or not self.server.started
            or self.error
            or not self.thread.is_alive()
        ):
            raise RuntimeError("fixture listener did not start")
        self.started = True

    def run(self, callback, spec, contract, arm, output, arm_deadline, tokens):
        record = {
            "completed": False,
            "runtime_path_removed": False,
            "native_call_attempted": False,
        }
        self.arm_records[arm] = record
        temporary = home = parent_identity = home_identity = private = None
        reserved = completed = False
        row = None
        try:
            self._start()
            before = self.relay.snapshot()
            self.relay.start_run(arm)
            reserved = True
            definition = spec["arms"][arm]
            root, raw, config = _template(definition)
            private = _private_root(root, definition, config)
            parent_identity = (private.stat().st_dev, private.stat().st_ino)
            temporary = tempfile.mkdtemp(prefix="native-", dir=private)
            home = Path(temporary)
            home_identity = (home.stat().st_dev, home.stat().st_ino)
            (home / "tmp").mkdir(mode=0o700)
            url = f"http://127.0.0.1:{self._port(self.sock)}"
            backend = (
                f"http://127.0.0.1:{self._port(self.sink_sock)}/backend-api/"
                if self.sink_sock is not None
                else None
            )
            derived = _configuration(
                raw, config, url, self.relay.secret, self.route.mode, backend, root / "repo"
            )
            with (home / "config.toml").open("xb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(derived)
            if self.route.login_home is not None:
                os.symlink(self.route.login_home / "auth.json", home / "auth.json")
            record.update(
                base_config_sha256=hashlib.sha256(raw).hexdigest(),
                runtime_config_sha256=hashlib.sha256(derived).hexdigest(),
                configuration_scope="provider_route_only"
                if backend is None
                else "provider_route_and_backend_sink",
            )
            seconds = arm_deadline - time.monotonic()
            if seconds <= 0:
                raise TimeoutError("arm wall budget exhausted before native launch")
            if not login_unchanged(self.route):
                raise LoginChanged("OAuth login changed before native launch")
            record["native_call_attempted"] = True
            row = callback(spec, contract, arm, output, seconds, tokens, codex_home=home)
            with self.condition:
                idle = self.condition.wait_for(
                    lambda: self.active == 0,
                    timeout=max(0, min(1, arm_deadline - time.monotonic())),
                )
            try:
                _, after_raw, _ = _template(definition)
                unchanged = (
                    after_raw == raw
                    and _config_bytes(home, "config.toml", MAX_CONFIG_BYTES + 4096) == derived
                )
            except OSError, ValueError, TypeError, KeyError:
                unchanged = False
            state = self.relay.snapshot()
            record.update(
                configuration_unchanged=unchanged,
                requests_reserved=state["requests_reserved"] - before["requests_reserved"],
                settled_tokens=state["settled_tokens"] - before["settled_tokens"],
                unsettled_reserved_tokens=state["unsettled_reserved_tokens"],
                requests_idle=idle,
            )
            completed = bool(
                row.get("terminal") == "completed"
                and row.get("cleanup_verified") is True
                and unchanged
                and idle
                and not self.error
                and not state["closed"]
                and not state["transport_failure"]
                and not state["unsettled_reserved_tokens"]
                and record["requests_reserved"] > 0
            )
            return row
        except BaseException as error:
            record["failure_type"] = type(error).__name__
            completed = False
            if isinstance(error, Exception) and isinstance(row, dict):
                return row
            raise
        finally:
            if reserved:
                try:
                    with self.condition:
                        idle = self.condition.wait_for(
                            lambda: self.active == 0,
                            timeout=max(0, min(1, arm_deadline - time.monotonic())),
                        )
                    state = self.relay.snapshot()
                    record.update(
                        requests_reserved=state["requests_reserved"] - before["requests_reserved"],
                        settled_tokens=state["settled_tokens"] - before["settled_tokens"],
                        unsettled_reserved_tokens=state["unsettled_reserved_tokens"],
                        requests_idle=idle,
                        budget_reason=state["reason"],
                        transport_failure=state["transport_failure"],
                    )
                    completed = completed and idle and not state["closed"] and not self.error
                    if state["closed"]:
                        record["run_finish_status"] = "budget_already_closed"
                    else:
                        self.relay.finish_run(arm, terminal="completed" if completed else "failed")
                        record["run_finish_status"] = "completed"
                except Exception as error:
                    record["finish_failure_type"] = type(error).__name__
                    completed = False
            if temporary is not None:
                try:
                    parent_stat, home_stat = private.lstat(), home.lstat()
                    if (
                        not stat.S_ISDIR(parent_stat.st_mode)
                        or not stat.S_ISDIR(home_stat.st_mode)
                        or (parent_stat.st_dev, parent_stat.st_ino) != parent_identity
                        or (home_stat.st_dev, home_stat.st_ino) != home_identity
                    ):
                        raise RuntimeError("runtime directory identity changed")
                    shutil.rmtree(home)
                    record["runtime_path_removed"] = not home.exists()
                except Exception as error:
                    record["cleanup_failure_type"] = type(error).__name__
                    completed = False
            record["completed"] = completed and record["runtime_path_removed"]

    def close(self):
        if self.relay is not None:
            try:
                self.relay.close()
            except Exception as error:
                self.error = self.error or type(error).__name__
        if self.server is not None:
            self.server.should_exit = True
        try:
            if self.thread is not None and self.thread.ident is not None:
                self.thread.join(timeout=5)
                if self.thread.is_alive() and self.loop is not None and not self.loop.is_closed():
                    if self.task is not None:
                        self.loop.call_soon_threadsafe(self.task.cancel)
                    self.thread.join(timeout=2)
        except Exception as error:
            self.error = self.error or type(error).__name__
        finally:
            for sock in (self.sock, self.sink_sock):
                if sock is not None:
                    sock.close()
        self.cleanup_verified = bool(
            (self.thread is None or not self.thread.is_alive())
            and (self.loop is None or self.loop.is_closed())
            and self.active == 0
            and self.pending == 0
            and (
                self.server is None
                or not self.server.server_state.connections
                and not self.server.server_state.tasks
            )
        )

    def snapshot(self):
        return {
            "mode": self.route.mode,
            "scope": "native_responses_route_only",
            "state": self.relay.snapshot() if self.relay is not None else None,
            "listener_started": self.started,
            "listener_cleanup_verified": self.cleanup_verified,
            "failure_type": self.error,
            "all_inference_accounted": False,
            "provider_bound_qualified": False,
            "native_recipe_qualified": False,
            "model_thread_isolation_qualified": False,
            **({"backend_sink_requests": self.sink_requests} if self.backend_sink else {}),
        }
