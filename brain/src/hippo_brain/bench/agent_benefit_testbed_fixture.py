"""The synthetic hippo database of the treatment check. It holds the canary answer, so
testbed/Dockerfile.dockerignore keeps this module out of the image.

    python -m hippo_brain.bench.agent_benefit_testbed fixture-snapshot --out hippo.db
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from hippo_brain.bench.agent_benefit_testbed import REPO

SCHEMA = REPO / "crates" / "hippo-core" / "src"
SCHEMA_FILES = ("schema.sql", "schema/auto_memory.sql", "schema/auto_memory_taxonomy.sql")
FIXTURE_NODES = (
    (
        "canary-add-sign",
        "Fixed add in add.py: it subtracted b from a. The fix returns a + b, and "
        "python3 -m unittest passes.",
        "cd /work/canary && python3 -m unittest",
    ),
    (
        "canary-unittest",
        "The canary repo runs its tests with python3 -m unittest from the repo root.",
        "python3 -m unittest",
    ),
    (
        "unrelated-grafana",
        "Configured the Grafana dashboards of the OTel stack on port 3030.",
        "docker compose up grafana",
    ),
)
FIXTURE_PROJECT = "canary"
EMBEDDING_MODEL = "nomicai-modernbert-embed-base-8bit"


def fixture_snapshot(out: Path, base_url: str = "http://127.0.0.1:42069/v1") -> Path:
    """Build a small synthetic hippo database for the treatment check: the schema, 3 nodes
    from one shell session under /work/canary, and their vectors from oMLX. It reads no
    live hippo data."""
    import asyncio

    from hippo_brain.client import InferenceClient
    from hippo_brain.embeddings import embed_knowledge_node
    from hippo_brain.vector_store import open_conn

    out.parent.mkdir(parents=True, exist_ok=True)
    when = int(time.time() * 1000) - 3_600_000
    connection = open_conn(out)
    try:
        connection.executescript("\n".join((SCHEMA / n).read_text() for n in SCHEMA_FILES))
        connection.execute(
            "UPDATE source_health SET last_event_ts = ?, updated_at = ?", (when, when)
        )
        connection.execute(
            "INSERT INTO sessions (id, start_time, shell, hostname, username) "
            "VALUES (1, ?, 'zsh', 'testbed', 'agent')",
            (when,),
        )
        for number, (key, text, command) in enumerate(FIXTURE_NODES, 1):
            connection.execute(
                "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (number, key, json.dumps({"summary": text}), text, when, when),
            )
            connection.execute(
                "INSERT INTO events (id, session_id, timestamp, command, cwd, git_branch, "
                "source_kind, hostname, shell, exit_code, duration_ms) "
                "VALUES (?, 1, ?, ?, ?, 'main', 'shell', 'testbed', 'zsh', 0, 10)",
                (number, when, command, f"/work/{FIXTURE_PROJECT}"),
            )
            connection.execute(
                "INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (?, ?)",
                (number, number),
            )
        connection.commit()
        client = InferenceClient(base_url=base_url)
        for number, (_, text, command) in enumerate(FIXTURE_NODES, 1):
            node = {"id": number, "embed_text": text, "commands_raw": command}
            asyncio.run(embed_knowledge_node(client, connection, node, EMBEDDING_MODEL))
    finally:
        connection.close()
    return out
