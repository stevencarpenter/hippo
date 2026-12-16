"""The task repos hold intentionally failing unittest files. pytest must not collect them,
also when it runs without the brain/pyproject.toml configuration, as from the repository
root. The builder copies only each task's repo/ directory, so this file reaches no run."""

collect_ignore_glob = ["*/repo"]
