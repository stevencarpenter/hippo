import logging

from hippo_brain.mcp_logging import setup_logging


def test_setup_logging_writes_to_stderr(capsys):
    logging.getLogger("test-mcp-stderr").handlers.clear()
    logger = setup_logging("test-mcp-stderr")
    assert logger.name == "test-mcp-stderr"
    assert logger.level == logging.INFO
    logger.info("test message")
    captured = capsys.readouterr()
    assert captured.out == "", "logging must not write to stdout (reserved for MCP stdio)"
    assert "test message" in captured.err
