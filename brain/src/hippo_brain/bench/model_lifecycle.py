from __future__ import annotations

import logging
import os
import time
from typing import Protocol, runtime_checkable

import httpx

from hippo_brain.bench import lms

logger = logging.getLogger(__name__)

_LOAD_TIMEOUT_SEC = 300.0
_HTTP_TIMEOUT_SEC = 30.0


class ModelLifecycleError(RuntimeError):
    """Raised when a model-lifecycle operation fails (no silent fallback)."""


@runtime_checkable
class ModelLifecycle(Protocol):
    """Select the resident model and return its load time in milliseconds."""

    def prepare(self, model_id: str) -> int:
        """Unload other models, load `model_id`, return load wall-clock ms."""
        ...


class OmlxLifecycle:
    """Drives oMLX's HTTP model-lifecycle API.

    Endpoints (relative to the `/v1` base_url):
      - GET  /models/status            -> {"models": [{"id", "loaded", ...}]}
      - POST /models/{id}/unload       -> {"status": "ok", ...}
      - POST /models/{id}/load         -> synchronous + idempotent; returns only
                                          once the model is resident. 404 if the
                                          model id is unknown.

    Auth: a `Bearer` header is sent only when OPENAI_API_KEY is set in the
    environment (oMLX may run without auth, in which case the header is omitted).
    """

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        api_key = os.environ.get("OPENAI_API_KEY")
        if api_key:
            return {"Authorization": f"Bearer {api_key}"}
        return {}

    def _loaded_model_ids(self) -> list[str]:
        url = f"{self.base_url}/models/status"
        try:
            resp = httpx.get(url, headers=self._headers(), timeout=_HTTP_TIMEOUT_SEC)
        except httpx.HTTPError as e:
            raise ModelLifecycleError(f"GET {url} failed: {e}") from e
        if resp.status_code >= 400:
            raise ModelLifecycleError(f"GET {url} returned HTTP {resp.status_code}: {resp.text}")
        data = resp.json()
        models = data.get("models", []) if isinstance(data, dict) else []
        return [m["id"] for m in models if isinstance(m, dict) and m.get("loaded")]

    def _unload(self, model_id: str) -> None:
        url = f"{self.base_url}/models/{model_id}/unload"
        try:
            resp = httpx.post(url, headers=self._headers(), timeout=_HTTP_TIMEOUT_SEC)
        except httpx.HTTPError as e:
            raise ModelLifecycleError(f"POST {url} failed: {e}") from e
        if resp.status_code == 404:
            return
        if resp.status_code >= 400:
            raise ModelLifecycleError(f"POST {url} returned HTTP {resp.status_code}: {resp.text}")

    def _load(self, model_id: str) -> None:
        url = f"{self.base_url}/models/{model_id}/load"
        try:
            resp = httpx.post(url, headers=self._headers(), timeout=_LOAD_TIMEOUT_SEC)
        except httpx.HTTPError as e:
            raise ModelLifecycleError(f"POST {url} failed: {e}") from e
        if resp.status_code == 404:
            message = resp.text
            try:
                body = resp.json()
                message = body.get("error", {}).get("message", message)
            except ValueError, AttributeError:
                pass
            raise ModelLifecycleError(f"model not found: {message}")
        if resp.status_code >= 400:
            raise ModelLifecycleError(f"POST {url} returned HTTP {resp.status_code}: {resp.text}")

    def prepare(self, model_id: str) -> int:
        """Unload every OTHER loaded model, then load `model_id`.

        Returns the load wall-clock in milliseconds. The oMLX load endpoint is
        synchronous and idempotent, so a re-load of an already-resident model
        returns promptly.
        """
        start = time.monotonic()
        for loaded_id in self._loaded_model_ids():
            if loaded_id != model_id:
                logger.info("unloading other model %s before loading %s", loaded_id, model_id)
                self._unload(loaded_id)
        self._load(model_id)
        return int((time.monotonic() - start) * 1000)


class LmsLifecycle:
    """Delegates to the LM Studio `lms` CLI wrapper (legacy backend)."""

    def prepare(self, model_id: str) -> int:
        """Unload all, settle, load target — preserving the old CLI behavior."""
        start = time.monotonic()
        lms.unload_all()
        time.sleep(1)
        lms.load(model_id)
        return int((time.monotonic() - start) * 1000)


def resolve_backend_name() -> str:
    """Read HIPPO_BENCH_MODEL_LIFECYCLE and return the selected backend name."""
    backend = os.environ.get("HIPPO_BENCH_MODEL_LIFECYCLE", "").strip().lower()
    if backend == "lms":
        return "lms"
    if backend in ("", "omlx"):
        return "omlx"
    raise ModelLifecycleError(
        f"unknown HIPPO_BENCH_MODEL_LIFECYCLE={backend!r} (expected 'omlx' or 'lms')"
    )


def get_model_lifecycle(base_url: str) -> ModelLifecycle:
    """Return the lifecycle client for the backend selected by HIPPO_BENCH_MODEL_LIFECYCLE."""
    if resolve_backend_name() == "lms":
        return LmsLifecycle()
    return OmlxLifecycle(base_url)
