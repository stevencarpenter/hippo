"""Reject release tags that disagree with the packages being shipped."""

import argparse
import runpy
from pathlib import Path

# Release CI uses only the standard library, without importing the brain package.
check_release_version = runpy.run_path(
    str(
        Path(__file__).resolve().parents[1] / "brain/src/hippo_brain/release_version.py"
    )
)["check_release_version"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="stable release tag, for example v1.0.0")
    args = parser.parse_args()
    try:
        version = check_release_version(Path(__file__).resolve().parents[1], args.tag)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"Release version validation failed: {exc}\n")
    print(f"Release {version}: manifests and lockfiles match")


if __name__ == "__main__":
    main()
