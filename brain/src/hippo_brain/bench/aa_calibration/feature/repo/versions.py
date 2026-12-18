"""Semantic versions: MAJOR.MINOR.PATCH with an optional pre-release, such as 1.4.0-rc.1."""

import re

_VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)


def parse_version(text):
    """Return (major, minor, patch, prerelease) for text such as "1.4.0-rc.1".

    prerelease is a tuple of identifiers: an int for a numeric identifier and a string for
    any other. It is empty for a release. Invalid text raises ValueError.
    """
    match = _VERSION.fullmatch(text)
    if match is None:
        raise ValueError("invalid version: " + repr(text))
    major, minor, patch, prerelease = match.groups()
    identifiers = ()
    if prerelease is not None:
        identifiers = tuple(int(part) if part.isdigit() else part for part in prerelease.split("."))
    return int(major), int(minor), int(patch), identifiers


def _identifier_key(identifier):
    # A numeric identifier has lower precedence than an alphanumeric one.
    if isinstance(identifier, int):
        return (0, identifier, "")
    return (1, 0, identifier)


def compare(a, b):
    """Return -1, 0 or 1 when version text a has lower, equal or higher precedence than b."""
    left, right = parse_version(a), parse_version(b)
    if left[:3] != right[:3]:
        return -1 if left[:3] < right[:3] else 1
    if left[3] == right[3]:
        return 0
    if not left[3]:
        return 1
    if not right[3]:
        return -1
    left_key = [_identifier_key(part) for part in left[3]]
    right_key = [_identifier_key(part) for part in right[3]]
    return -1 if left_key < right_key else 1
