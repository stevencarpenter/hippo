import re
from pathlib import Path

import pytest


_EXTERNAL_URL = re.compile(r"""\b[a-z][a-z\d+.-]*://[^\s<>()`"']+""", re.IGNORECASE)
_LOCAL_DOC = re.compile(
    r"(?<![\w./-])(?:docs/(?:[\w./-]*[\w/])?|(?:[\w.-]+/)*[\w.-]+\.md(?!\w|\.\w))"
)


def _doc_paths(text: str) -> set[str]:
    return set(_LOCAL_DOC.findall(_EXTERNAL_URL.sub(" ", text)))


def _assert_doc_paths_exist(root: Path, text: str) -> None:
    missing = sorted(path for path in _doc_paths(text) if not (root / path).exists())
    assert not missing, f"Missing documentation references: {', '.join(missing)}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("`docs/`", {"docs/"}),
        ("`docs/capture/`", {"docs/capture/"}),
        ("Read docs/capture/anti-patterns.md.", {"docs/capture/anti-patterns.md"}),
        ("[schema](docs/schema.md#migration)", {"docs/schema.md"}),
        ("[brain](brain/README.md)", {"brain/README.md"}),
        ("[capture]: docs/capture/anti-patterns.md", {"docs/capture/anti-patterns.md"}),
        ("`docs/research/2026-12-11_test.md`", {"docs/research/2026-12-11_test.md"}),
        ("`README.md` and `CONTRIBUTING.md`", {"README.md", "CONTRIBUTING.md"}),
        ("Read README.md.", {"README.md"}),
        ("README.mdx and README.md.bak", set()),
        ("`CLAUDE.md` links to `AGENTS.md`.", {"CLAUDE.md", "AGENTS.md"}),
        ("[external](https://example.test/docs/absent.md)", set()),
        ("https://example.test/README.md", set()),
        ("https://example-host.test/?ref=docs/absent.md", set()),
        ("HTTPS://example.test/#docs/absent.md", set()),
        (
            "[external](https://example.test/docs/absent.md)[local](docs/schema.md)",
            {"docs/schema.md"},
        ),
        ("No documentation reference.", set()),
    ],
)
def test_doc_path_extraction(text: str, expected: set[str]) -> None:
    assert _doc_paths(text) == expected


def test_missing_file_is_rejected_even_when_parent_exists(tmp_path: Path) -> None:
    (tmp_path / "docs/capture").mkdir(parents=True)
    with pytest.raises(AssertionError, match="docs/capture/anti-patterns.md"):
        _assert_doc_paths_exist(tmp_path, "[guide](docs/capture/anti-patterns.md)")


def test_missing_directory_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    with pytest.raises(AssertionError, match="docs/capture-reliability/"):
        _assert_doc_paths_exist(tmp_path, "`docs/capture-reliability/`")


def test_renamed_document_requires_reference_update(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    source = docs / "old.md"
    source.write_text("Guide", encoding="utf-8")
    _assert_doc_paths_exist(tmp_path, "`docs/old.md`")
    source.rename(docs / "new.md")
    with pytest.raises(AssertionError, match="docs/old.md"):
        _assert_doc_paths_exist(tmp_path, "`docs/old.md`")
    _assert_doc_paths_exist(tmp_path, "`docs/new.md`")


def test_agents_documentation_references_exist() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert _doc_paths(text), "AGENTS.md must contain local documentation references"
    _assert_doc_paths_exist(root, text)
