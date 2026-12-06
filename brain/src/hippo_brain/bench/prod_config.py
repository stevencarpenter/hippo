from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path

DEFAULT_BRAIN_PORT = 9175
DEFAULT_INFERENCE_BASE_URL = "http://127.0.0.1:42069/v1"
DEFAULT_EMBEDDING_MODEL = "nomicai-modernbert-embed-base-8bit"


def _config_path() -> Path:
    """The XDG specification treats an empty XDG_CONFIG_HOME as unset."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "hippo" / "config.toml"


def resolve_prod_brain_port(config_path: Path | None = None) -> int:
    """Return `[brain].port` from prod config.toml, or DEFAULT_BRAIN_PORT.

    Returns the default silently for the normal "no config file" case, and
    with a stderr warning for unreadable, malformed, or out-of-spec values.
    """
    path = config_path or _config_path()
    if not path.exists():
        return DEFAULT_BRAIN_PORT
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return DEFAULT_BRAIN_PORT
    except (PermissionError, IsADirectoryError) as e:
        _warn(f"cannot read {path}: {e!s}")
        return DEFAULT_BRAIN_PORT
    except tomllib.TOMLDecodeError as e:
        _warn(f"malformed TOML in {path}: {e!s}")
        return DEFAULT_BRAIN_PORT

    brain_section = data.get("brain", {})
    if not isinstance(brain_section, dict):
        _warn(
            f"[brain] in {path} is not a table "
            f"(got {type(brain_section).__name__}={brain_section!r})"
        )
        return DEFAULT_BRAIN_PORT

    port = brain_section.get("port", DEFAULT_BRAIN_PORT)
    if not isinstance(port, int) or isinstance(port, bool):
        _warn(f"[brain].port in {path} is not an integer (got {type(port).__name__}={port!r})")
        return DEFAULT_BRAIN_PORT
    if not 1 <= port <= 65535:
        _warn(f"[brain].port in {path} is out of range (got {port})")
        return DEFAULT_BRAIN_PORT
    return port


def _warn(msg: str) -> None:
    print(
        f"warning: {msg}; defaulting to brain port {DEFAULT_BRAIN_PORT}",
        file=sys.stderr,
    )


def _warn_str(msg: str, label: str, default: str) -> None:
    print(
        f"warning: {msg}; defaulting {label} to {default!r}",
        file=sys.stderr,
    )


def default_prod_brain_url(config_path: Path | None = None) -> str:
    return f"http://127.0.0.1:{resolve_prod_brain_port(config_path)}"


def _read_toml_str(
    config_path: Path | None,
    section: str,
    key: str,
    default: str,
    label: str,
) -> str:
    path = config_path or _config_path()
    if not path.exists():
        return default
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return default
    except (PermissionError, IsADirectoryError) as e:
        _warn_str(f"cannot read {path}: {e!s}", label, default)
        return default
    except tomllib.TOMLDecodeError as e:
        _warn_str(f"malformed TOML in {path}: {e!s}", label, default)
        return default

    section_data = data.get(section, {})
    if not isinstance(section_data, dict):
        _warn_str(
            f"[{section}] in {path} is not a table "
            f"(got {type(section_data).__name__}={section_data!r})",
            label,
            default,
        )
        return default

    value = section_data.get(key, default)
    if not isinstance(value, str):
        _warn_str(
            f"[{section}].{key} in {path} is not a string (got {type(value).__name__}={value!r})",
            label,
            default,
        )
        return default
    return value


def default_inference_base_url(config_path: Path | None = None) -> str:
    """Return `[inference].base_url` from prod config.toml, or DEFAULT_INFERENCE_BASE_URL.

    Returns the default silently for the normal "no config file" and
    "missing [inference] section" cases. Warns to stderr for unreadable,
    malformed, or non-string values.
    """
    return _read_toml_str(
        config_path,
        section="inference",
        key="base_url",
        default=DEFAULT_INFERENCE_BASE_URL,
        label="inference base_url",
    )


def default_embedding_model(config_path: Path | None = None) -> str:
    """Return `[models].embedding` from prod config.toml, or DEFAULT_EMBEDDING_MODEL.

    Returns the default silently for the normal "no config file" and
    "missing [models] section" cases. Warns to stderr for unreadable,
    malformed, or non-string values.
    """
    return _read_toml_str(
        config_path,
        section="models",
        key="embedding",
        default=DEFAULT_EMBEDDING_MODEL,
        label="models.embedding",
    )
