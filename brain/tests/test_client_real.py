from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import httpx
import pytest

from hippo_brain import client as client_module
from hippo_brain.client import InferenceClient


@pytest.fixture
def client():
    return InferenceClient(base_url="http://localhost:1234/v1", timeout=5.0)


def _mock_response(status_code: int, body: dict) -> httpx.Response:
    """HTTPX requires a request on the response before raise_for_status can run."""
    resp = httpx.Response(
        status_code,
        json=body,
        request=httpx.Request("POST", "http://localhost:1234/v1/fake"),
    )
    return resp


@pytest.mark.parametrize("status", [400, 500])
async def test_embed_includes_response_body_in_error(client, status):
    mock_resp = _mock_response(status, {"error": "embedding model not loaded"})
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
        with pytest.raises(httpx.HTTPStatusError, match="embedding model not loaded"):
            await client.embed(texts=["hi"])


async def test_chat_error_with_empty_body_does_not_blow_up(client):
    mock_resp = httpx.Response(
        503,
        content=b"",
        request=httpx.Request("POST", "http://localhost:1234/v1/fake"),
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.chat(messages=[{"role": "user", "content": "hi"}])
    assert "Body:" not in str(exc_info.value)


async def test_chat_400_with_crash_body_increments_crash_counter(client, monkeypatch):
    mock_counter = MagicMock()
    monkeypatch.setattr(client_module, "_inference_crashes", mock_counter)
    mock_resp = _mock_response(
        400,
        {"error": "The MODEL HAS CRASHED without additional information. (Exit code: null)"},
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
        with pytest.raises(httpx.HTTPStatusError):
            await client.chat(messages=[{"role": "user", "content": "hi"}])
    mock_counter.add.assert_called_once_with(1)


async def test_chat_400_with_non_crash_body_does_not_increment_crash_counter(client, monkeypatch):
    mock_counter = MagicMock()
    monkeypatch.setattr(client_module, "_inference_crashes", mock_counter)
    mock_resp = _mock_response(400, {"error": "Context history must not be empty."})
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
        with pytest.raises(httpx.HTTPStatusError, match="Context history must not be empty"):
            await client.chat(messages=[{"role": "user", "content": "hi"}])
    mock_counter.add.assert_not_called()


async def test_embed_400_with_crash_body_also_increments_crash_counter(client, monkeypatch):
    mock_counter = MagicMock()
    monkeypatch.setattr(client_module, "_inference_crashes", mock_counter)
    mock_resp = _mock_response(
        400,
        {"error": "The model has crashed without additional information."},
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
        with pytest.raises(httpx.HTTPStatusError):
            await client.embed(texts=["hi"])
    mock_counter.add.assert_called_once_with(1)


async def test_chat_400_body_extraction_failure_does_not_mask_http_error(client):
    mock_resp = _mock_response(400, {"error": "real LM Studio reason"})
    with patch.object(httpx.Response, "text", new_callable=PropertyMock) as mock_text:
        mock_text.side_effect = UnicodeDecodeError("utf-8", b"", 0, 1, "bad")
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await client.chat(messages=[{"role": "user", "content": "hi"}])
    assert isinstance(exc_info.value, httpx.HTTPStatusError)
    assert "Body:" not in str(exc_info.value)
    assert exc_info.value.response.status_code == 400


async def test_embed_returns_embeddings(client):
    mock_resp = _mock_response(
        200,
        {
            "data": [
                {"embedding": [0.1, 0.2, 0.3]},
                {"embedding": [-0.4, 0.0, 0.5]},
            ]
        },
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp):
        result = await client.embed(texts=["hello", "world"], model="embed-model")
    assert result == [[0.1, 0.2, 0.3], [-0.4, 0.0, 0.5]]


async def test_is_reachable_returns_true(client):
    mock_resp = httpx.Response(
        200,
        json={"data": []},
        request=httpx.Request("GET", "http://localhost:1234/v1/models"),
    )
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
        assert await client.is_reachable() is True


async def test_is_reachable_returns_false_on_connection_error(client):
    with patch(
        "httpx.AsyncClient.get",
        new_callable=AsyncMock,
        side_effect=httpx.ConnectError("Connection refused"),
    ):
        assert await client.is_reachable() is False


async def test_is_reachable_returns_false_on_non_200(client):
    mock_resp = httpx.Response(
        503,
        json={"error": "unavailable"},
        request=httpx.Request("GET", "http://localhost:1234/v1/models"),
    )
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_resp):
        assert await client.is_reachable() is False


async def test_chat_with_custom_params():
    mock_resp = _mock_response(
        200,
        {"choices": [{"message": {"role": "assistant", "content": "result"}}]},
    )
    client = InferenceClient(base_url="http://localhost:1234/v1/")
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp) as m:
        result = await client.chat(
            messages=[{"role": "user", "content": "hi"}],
            model="my-model",
            temperature=0.7,
            max_tokens=512,
        )
    assert result == "result"
    assert client.base_url == "http://localhost:1234/v1"
    assert m.call_args.args == ("http://localhost:1234/v1/chat/completions",)
    body = m.call_args.kwargs["json"]
    assert body["temperature"] == 0.7
    assert body["max_tokens"] == 512
    assert body["model"] == "my-model"


def test_client_default_timeout():
    c = InferenceClient()
    assert c.timeout == 300.0
