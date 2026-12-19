"""The test bed model routes and the pinned price table. No network and no credential.

Each route names the relay path that pi posts to, the one upstream URL that the relay may
call, the wire format, the model, the credential header and the keychain item. The price
table in `config/agent-benefit-prices-v1.json` gives the USD rates of each paid route. The
spec and each run record hold its sha256. Spend is counted in integer nano-USD, so a sum of
settlements never drifts.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Literal

PRICES = Path(__file__).resolve().parents[4] / "config" / "agent-benefit-prices-v1.json"
PRICES_VERSION = "agent-benefit-prices-v1"
NANOS = 10**9
"""Nano-USD in one USD."""
INPUT_OVERHEAD_TOKENS = 4096
"""Tokens that a provider adds to a request beyond its bytes, such as the tool-use system
prompt. A byte-level tokenizer gives at most one token for each byte, so the input of a
request is at most its byte count plus this overhead."""

Wire = Literal["responses", "chat_completions", "messages"]
Auth = Literal["bearer", "x-api-key"]
ANT_COMMAND = ("ant", "auth", "print-credentials", "--access-token")
"""Prints only the access token of the Anthropic CLI login. The form without the flag
prints the whole credential, so the controller never runs it."""


@dataclass(frozen=True)
class Credential:
    """One place the controller can read a provider key on the host, and the upstream
    header that carries it. `keychain` is a macOS keychain item. `ant_cli` is a short-lived
    access token from `ant auth login`, read fresh at each run start."""

    source: Literal["keychain", "ant_cli"]
    auth: Auth
    service: str | None = None

    def command(self) -> list[str]:
        if self.source == "keychain":
            return ["security", "find-generic-password", "-s", self.service, "-w"]
        return list(ANT_COMMAND)


@dataclass(frozen=True)
class Price:
    """Nano-USD per token, which is USD per million tokens times 1,000."""

    input: int
    output: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int

    @property
    def input_ceiling(self) -> int:
        """The highest rate that an input token can cost."""
        return max(self.input, self.cache_read, self.cache_write_5m, self.cache_write_1h)

    def as_json(self) -> dict:
        return vars(self).copy()


@dataclass(frozen=True)
class Usage:
    """The usage of one response. `input` counts every input token, cached or not, and
    `cache_read`, `cache_write_5m` and `cache_write_1h` are parts of it."""

    input: int
    output: int
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    reasoning: int | None = None
    reported_nanos: int | None = None
    """The cost that the provider reported, or None when it reports none."""

    def __post_init__(self) -> None:
        counts = (self.input, self.output, self.cache_read, self.cache_write_5m)
        if not all(type(n) is int and n >= 0 for n in (*counts, self.cache_write_1h)):
            raise ValueError("usage counts must be non-negative integers")
        if self.cache_read + self.cache_write_5m + self.cache_write_1h > self.input:
            raise ValueError("cached input exceeds the input")
        if self.reasoning is not None and not (
            type(self.reasoning) is int and 0 <= self.reasoning <= self.output
        ):
            raise ValueError("reasoning exceeds the output")

    @property
    def total(self) -> int:
        return self.input + self.output

    def receipt(self) -> dict:
        """The Responses usage shape that `receipt_usage` in the request budget reads."""
        return {
            "input_tokens": self.input,
            "output_tokens": self.output,
            "total_tokens": self.total,
            "input_tokens_details": {"cached_tokens": self.cache_read},
            "output_tokens_details": None
            if self.reasoning is None
            else {"reasoning_tokens": self.reasoning},
        }

    def cost(self, price: Price) -> int:
        """The nano-USD of this usage at the table rates."""
        uncached = self.input - self.cache_read - self.cache_write_5m - self.cache_write_1h
        return (
            uncached * price.input
            + self.cache_read * price.cache_read
            + self.cache_write_5m * price.cache_write_5m
            + self.cache_write_1h * price.cache_write_1h
            + self.output * price.output
        )


@dataclass(frozen=True)
class Route:
    name: str
    wire: Wire
    path: str
    """The relay path that pi posts to."""
    upstream: str | None
    """The only URL that the relay calls. The local route takes the host oMLX URL instead."""
    model: str | None
    """The upstream model id. The local route takes it from the run."""
    response_models: tuple[str, ...] = ()
    """The model names that the provider may report for `model`."""
    pi_provider: str = "omlx"
    """The provider id in testbed/pi-agent/models.json."""
    credentials: tuple[Credential, ...] = ()
    """The credential sources of a paid route, in order of preference."""
    routing: str | None = None
    """The OpenRouter provider routing object as JSON. Each request must send it unchanged."""
    max_output_tokens: int | None = None
    reports_cost: bool = False

    @property
    def paid(self) -> bool:
        return bool(self.credentials)

    @property
    def pi_model(self) -> str | None:
        return None if self.model is None else f"{self.pi_provider}/{self.model}"

    def routing_object(self) -> dict | None:
        return None if self.routing is None else json.loads(self.routing)

    def upstream_headers(self, key: str, auth: Auth) -> dict[str, str]:
        """The credential headers of the upstream request. Never log the result."""
        if auth not in {credential.auth for credential in self.credentials}:
            raise ValueError("this route takes no such credential")
        version = {"anthropic-version": ANTHROPIC_VERSION} if self.wire == "messages" else {}
        if auth == "bearer":
            return {"authorization": f"Bearer {key}"} | version
        return {"x-api-key": key} | version


ANTHROPIC_VERSION = "2023-06-01"
OPENROUTER_PROVIDER = "coreweave"
"""The one OpenRouter provider of the DeepSeek route. Its only endpoint for the model,
coreweave/fp8, lists the model's own price with no time-of-day change. The design doc
records why."""

ROUTES: dict[str, Route] = {
    "local": Route("local", "responses", "/responses", None, None),
    "openrouter": Route(
        "openrouter",
        "chat_completions",
        "/chat/completions",
        "https://openrouter.ai/api/v1/chat/completions",
        "deepseek/deepseek-v4.1-flash-1214",
        ("deepseek/deepseek-v4.1-flash-1214", "deepseek/deepseek-v4.1-flash-20261214"),
        pi_provider="hippo-openrouter",
        credentials=(Credential("keychain", "bearer", "hippo-testbed-openrouter"),),
        routing=json.dumps({"order": [OPENROUTER_PROVIDER], "allow_fallbacks": False}),
        max_output_tokens=32768,
        reports_cost=True,
    ),
    "anthropic": Route(
        "anthropic",
        "messages",
        "/v1/messages",
        "https://api.anthropic.com/v1/messages",
        "claude-opus-5-5",
        ("claude-opus-5-5",),
        pi_provider="hippo-anthropic",
        # A Console API key in the keychain is preferred. Without one, the access token of
        # the owner's `ant auth login` to the Console organization goes as a bearer token.
        credentials=(
            Credential("keychain", "x-api-key", "hippo-testbed-anthropic"),
            Credential("ant_cli", "bearer"),
        ),
        max_output_tokens=32000,
    ),
}


def usd_nanos(value: object, *, ceiling: bool = False) -> int:
    """A positive or zero USD amount in nano-USD, rounded down, or up with ceiling."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("a USD amount must be a number")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("a USD amount must be finite and not negative")
    rounding = ROUND_CEILING if ceiling else ROUND_FLOOR
    return int((amount * NANOS).to_integral_value(rounding=rounding))


def _rate(value: object) -> int:
    """USD per million tokens as nano-USD per token. Refuse a rate finer than that."""
    nanos = usd_nanos(value) // 10**6
    if Decimal(str(value)) * 1000 != nanos:
        raise ValueError("a price must be a whole number of nano-USD per token")
    return nanos


def load_prices(path: Path = PRICES) -> tuple[dict[str, Price], str]:
    """The price of each paid route and the sha256 of the table bytes."""
    data = path.read_bytes()
    table = json.loads(data)
    if not isinstance(table, dict) or table.get("version") != PRICES_VERSION:
        raise ValueError("unsupported price table")
    found = {}
    for name, entry in table.get("routes", {}).items():
        route = ROUTES.get(name)
        if route is None or not route.paid or entry.get("model") != route.model:
            raise ValueError(f"the price table names another route or model: {name}")
        found[name] = Price(**{key: _rate(entry[key]) for key in Price.__dataclass_fields__})
    if set(found) != {name for name, route in ROUTES.items() if route.paid}:
        raise ValueError("the price table must price every paid route")
    return found, hashlib.sha256(data).hexdigest()


def reservation(price: Price, request_bytes: int, max_output: int) -> int:
    """The most nano-USD that one request can cost: every input token at the highest input
    rate and the whole output limit at the output rate."""
    return (request_bytes + INPUT_OVERHEAD_TOKENS) * price.input_ceiling + max_output * price.output
