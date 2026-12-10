"""Local-model supply chain: a pinned Ollama digest must fail closed.

Pulling by name means the registry decides what code runs locally. A pinned
``extra: model_digest`` in ``providers.yaml`` turns "the tag was re-pushed" into a
mismatch error instead of silently using the replacement.

The tests drive the shared HTTP seam (same as ``test_providers_mapping``): the
provider's real request serialisation stays on the hook, only the socket is removed.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

import soapbot.net.client as net_client
from soapbot.providers.base import ChatMessage, ChatRequest, ProviderConfig, ProviderError
from soapbot.providers.ollama import OllamaProvider

PINNED = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64


def _route(handler: Any) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append({"method": request.method, "url": str(request.url)})
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), timeout=5.0)

    class _StubRegistry:
        def get(self) -> httpx.AsyncClient:
            return client

        async def aclose(self) -> None:
            await client.aclose()

    return seen, _StubRegistry()


@pytest.fixture(autouse=True)
def _isolate_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    # outbound_client caches the registry object, so each test installs its own; the
    # fixture only guarantees a test cannot inherit one installed by another.
    monkeypatch.setattr(net_client, "_registry", net_client._Registry())


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[dict[str, Any]]:
    seen, registry = _route(handler)
    monkeypatch.setattr(net_client, "_registry", registry)
    return seen


def _config(digest: str = "", model: str = "llama3.1") -> ProviderConfig:
    return ProviderConfig(
        id="ollama",
        kind="ollama",
        model=model,
        base_url="http://127.0.0.1:11434",
        extra={"model_digest": digest} if digest else {},
    )


def _request() -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content="hi")])


@pytest.mark.asyncio
async def test_a_matching_digest_lets_the_call_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={"models": [{"name": "llama3.1:latest", "digest": PINNED}]},
            )
        return httpx.Response(200, json={"message": {"content": "ok"}})

    seen = _install(monkeypatch, handler)
    reply = await OllamaProvider(_config(PINNED)).chat(_request())

    assert reply.content == "ok"
    assert [entry["url"] for entry in seen] == [
        "http://127.0.0.1:11434/api/tags",
        "http://127.0.0.1:11434/api/chat",
    ]


@pytest.mark.asyncio
async def test_a_mismatched_digest_blocks_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "llama3.1", "digest": OTHER}]})

    seen = _install(monkeypatch, handler)

    with pytest.raises(ProviderError, match="digest mismatch"):
        await OllamaProvider(_config(PINNED)).chat(_request())

    # Only the check ran; the model was never invoked.
    assert [entry["url"] for entry in seen] == ["http://127.0.0.1:11434/api/tags"]


@pytest.mark.asyncio
async def test_a_missing_model_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "other:latest", "digest": PINNED}]})

    _install(monkeypatch, handler)

    with pytest.raises(ProviderError, match="not found"):
        await OllamaProvider(_config(PINNED)).chat(_request())


@pytest.mark.asyncio
async def test_without_a_pin_no_check_is_made(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat", "an unpinned provider must not probe /api/tags"
        return httpx.Response(200, json={"message": {"content": "ok"}})

    seen = _install(monkeypatch, handler)
    await OllamaProvider(_config()).chat(_request())

    assert len(seen) == 1


@pytest.mark.asyncio
async def test_the_stream_path_checks_too(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.1", "digest": OTHER}]})
        return httpx.Response(200, text=json.dumps({"message": {"content": "x"}}) + "\n")

    _install(monkeypatch, handler)

    provider = OllamaProvider(_config(PINNED))
    with pytest.raises(ProviderError, match="digest mismatch"):
        async for _ in provider.stream(_request()):
            pass
