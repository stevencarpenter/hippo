"""Check release metadata without building, executing or publishing a candidate."""

import re
import tomllib
from pathlib import Path

RELEASE_METADATA_FILES = ("Cargo.toml", "brain/pyproject.toml", "Cargo.lock", "brain/uv.lock")


def check_release_version(root: Path, tag: str) -> str:
    if not re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag):
        raise ValueError(f"expected a stable release tag vX.Y.Z, got {tag!r}")
    version = tag[1:]
    manifests = (
        ("Cargo.toml", ("workspace", "package", "version")),
        ("brain/pyproject.toml", ("project", "version")),
    )
    for filename, keys in manifests:
        value = tomllib.loads((root / filename).read_text())
        for key in keys:
            value = value[key]
        if value != version:
            raise ValueError(f"{filename}: version {value!r} does not match {tag}")
    for filename, names in (
        ("Cargo.lock", ("hippo-core", "hippo-daemon")),
        ("brain/uv.lock", ("hippo-brain",)),
    ):
        packages = tomllib.loads((root / filename).read_text())["package"]
        for name in names:
            versions = [package["version"] for package in packages if package["name"] == name]
            if versions != [version]:
                raise ValueError(f"{filename}: {name} versions {versions!r} do not match {tag}")
    return version
