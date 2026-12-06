from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from hippo_brain import client as client_mod
from hippo_brain.client import InferenceClient, _parse_embed_response


def test_parse_embed_response_raises_on_null_element():
    response = {
        "data": [
            {"embedding": [0.1, 0.2, 0.3]},
            {"embedding": [None, None, None]},
        ],
    }
    with pytest.raises(ValueError, match=r"None at item\[1\]\.embedding\[0\]"):
        _parse_embed_response(response, source="http://omlx-test/v1")


def test_parse_embed_response_raises_on_null_buried_mid_vector():
    response = {
        "data": [
            {"embedding": [0.1, 0.2, None, 0.4]},
        ],
    }
    with pytest.raises(ValueError, match=r"None at item\[0\]\.embedding\[2\]"):
        _parse_embed_response(response, source="http://test/v1")


def _fake_chat_response():
    resp = MagicMock()
    resp.raise_for_status = MagicMock(return_value=None)
    resp.json = MagicMock(return_value={"choices": [{"message": {"content": "hello-from-server"}}]})
    return resp


def _fake_embed_response():
    resp = MagicMock()
    resp.raise_for_status = MagicMock(return_value=None)
    resp.json = MagicMock(return_value={"data": [{"embedding": [0.1, 0.2, 0.3]}]})
    return resp


def _patch_async_client(monkeypatch, post_mock):
    fake_client = MagicMock()
    fake_client.post = post_mock
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=fake_client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(client_mod.httpx, "AsyncClient", MagicMock(return_value=ctx))
    return post_mock


async def test_chat_retries_on_transient_then_succeeds(monkeypatch):
    post = AsyncMock(
        side_effect=[
            httpx.RemoteProtocolError("peer closed connection"),
            _fake_chat_response(),
        ]
    )
    _patch_async_client(monkeypatch, post)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(client_mod, "_sleep", sleep_mock)

    c = InferenceClient(base_url="http://x/v1", timeout=1.0)
    result = await c.chat(messages=[{"role": "user", "content": "hi"}])

    assert result == "hello-from-server"
    assert post.await_count == 2
    sleep_mock.assert_awaited_once_with(0.5)


async def test_chat_exhausts_retries_then_raises(monkeypatch):
    post = AsyncMock(side_effect=httpx.RemoteProtocolError("peer closed connection"))
    _patch_async_client(monkeypatch, post)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(client_mod, "_sleep", sleep_mock)

    c = InferenceClient(base_url="http://x/v1", timeout=1.0, max_retries=3)
    with pytest.raises(httpx.RemoteProtocolError):
        await c.chat(messages=[{"role": "user", "content": "hi"}])

    assert post.await_count == 3
    assert [call.args[0] for call in sleep_mock.await_args_list] == [0.5, 1.0]


async def test_chat_does_not_retry_on_http_status_error(monkeypatch):
    counter = MagicMock()
    monkeypatch.setattr(client_mod, "_inference_errors", counter)

    def raise_500(*_a, **_k):
        raise httpx.HTTPStatusError("500", request=MagicMock(), response=MagicMock())

    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=raise_500)
    post = AsyncMock(return_value=resp)
    _patch_async_client(monkeypatch, post)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(client_mod, "_sleep", sleep_mock)

    c = InferenceClient(base_url="http://x/v1", timeout=1.0)
    with pytest.raises(httpx.HTTPStatusError):
        await c.chat(messages=[{"role": "user", "content": "hi"}])

    assert post.await_count == 1
    sleep_mock.assert_not_awaited()
    counter.add.assert_called_once_with(1, {"method": "chat", "error_type": "status"})


@pytest.mark.parametrize("max_retries", [0, -1])
def test_inference_client_rejects_nonpositive_max_retries(max_retries):
    with pytest.raises(ValueError, match="max_retries must be >= 1"):
        InferenceClient(base_url="http://x/v1", max_retries=max_retries)


async def test_embed_retries_on_transient_then_succeeds(monkeypatch):
    post = AsyncMock(
        side_effect=[
            httpx.ConnectError("connection refused"),
            _fake_embed_response(),
        ]
    )
    _patch_async_client(monkeypatch, post)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(client_mod, "_sleep", sleep_mock)

    c = InferenceClient(base_url="http://x/v1", timeout=1.0)
    result = await c.embed(["some text"])

    assert result == [[0.1, 0.2, 0.3]]
    assert post.await_count == 2
    sleep_mock.assert_awaited_once_with(0.5)


async def test_chat_error_type_transport(monkeypatch):
    post = AsyncMock(side_effect=httpx.RemoteProtocolError("peer closed"))
    _patch_async_client(monkeypatch, post)
    monkeypatch.setattr(client_mod, "_sleep", AsyncMock())

    recorded: list[dict] = []
    counter = MagicMock()
    counter.add = MagicMock(side_effect=lambda n, attrs: recorded.append(attrs))
    monkeypatch.setattr(client_mod, "_inference_errors", counter)

    c = InferenceClient(base_url="http://x/v1", timeout=1.0, max_retries=1)
    with pytest.raises(httpx.TransportError):
        await c.chat(messages=[{"role": "user", "content": "hi"}])

    assert len(recorded) == 1
    assert recorded[0] == {"method": "chat", "error_type": "transport"}


async def test_embed_error_type_parse(monkeypatch):
    resp = MagicMock()
    resp.raise_for_status = MagicMock(return_value=None)
    resp.json = MagicMock(return_value={"data": [{"embedding": [None, None]}]})
    post = AsyncMock(return_value=resp)
    _patch_async_client(monkeypatch, post)
    monkeypatch.setattr(client_mod, "_sleep", AsyncMock())

    recorded: list[dict] = []
    counter = MagicMock()
    counter.add = MagicMock(side_effect=lambda n, attrs: recorded.append(attrs))
    monkeypatch.setattr(client_mod, "_inference_errors", counter)

    c = InferenceClient(base_url="http://x/v1", timeout=1.0)
    with pytest.raises(ValueError):
        await c.embed(["text"])

    assert len(recorded) == 1
    assert recorded[0] == {"method": "embed", "error_type": "parse"}
