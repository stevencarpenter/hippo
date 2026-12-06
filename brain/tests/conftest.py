import sqlite3
import tempfile
from pathlib import Path

import pytest

# Pytest can run this teardown while shutil.rmtree is still patched.
from shutil import rmtree as _rmtree

SCHEMA_PATH = Path(__file__).parent.parent.parent / "crates" / "hippo-core" / "src" / "schema.sql"
AUTO_MEMORY_SCHEMA_PATH = (
    Path(__file__).parent.parent.parent
    / "crates"
    / "hippo-core"
    / "src"
    / "schema"
    / "auto_memory.sql"
)
AUTO_MEMORY_TAXONOMY_SCHEMA_PATH = (
    Path(__file__).parent.parent.parent
    / "crates"
    / "hippo-core"
    / "src"
    / "schema"
    / "auto_memory_taxonomy.sql"
)


@pytest.fixture(autouse=True)
def _private_jev_socket_root():
    """macOS limits AF_UNIX socket paths, and TMPDIR can be too long."""
    from hippo_brain import jev_key_socket

    root = Path(tempfile.mkdtemp(prefix="hs-", dir="/tmp"))
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("HIPPO_JEV_KEY_SOCKET", raising=False)
        patch.delenv("HIPPO_JEV_RERANK", raising=False)
        patch.setattr(jev_key_socket, "_user_home", lambda: root / "home")
        patch.setattr(jev_key_socket, "_FALLBACK_ROOT", root)
        yield root
    _rmtree(root, ignore_errors=True)


@pytest.fixture
def tmp_db():
    schema = (
        SCHEMA_PATH.read_text()
        + "\n"
        + AUTO_MEMORY_SCHEMA_PATH.read_text()
        + "\n"
        + AUTO_MEMORY_TAXONOMY_SCHEMA_PATH.read_text()
    )
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db_path = Path(tmp.name)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(schema)
    conn.commit()

    yield conn, db_path

    conn.close()
    db_path.unlink(missing_ok=True)
    db_path.with_suffix(".db-wal").unlink(missing_ok=True)
    db_path.with_suffix(".db-shm").unlink(missing_ok=True)


@pytest.fixture
def mock_inference_response():
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": '{"summary": "Ran cargo test", "intent": "testing", "outcome": "success", "entities": {"projects": ["hippo"], "tools": ["cargo"], "files": [], "services": [], "errors": []}, "tags": ["rust", "testing"], "embed_text": "cargo test hippo-core all tests passed"}',
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
    }
