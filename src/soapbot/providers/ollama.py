"""Ollama provider for fully local inference.

Uses ``/api/chat`` with ``images`` as bare base64 (Ollama's convention differs
from OpenAI's ``image_url`` part shape).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

from soapbot.net import drain_capped, outbound_client
from soapbot.providers.base import (
    BaseProvider,
    CapabilitySlot,
    ChatRequest,
    ChatResponse,
    ProviderConfig,
    ProviderError,
    retry_after_of,
)

logger = logging.getLogger(__name__)


class OllamaProvider(BaseProvider):
    kind = "ollama"
    slots = frozenset({CapabilitySlot.CHAT, CapabilitySlot.STREAM, CapabilitySlot.VISION})

    def __init__(self, config: ProviderConfig) -> None:
        super().__init__(config)
        self._base = (config.base_url or "http://127.0.0.1:11434").rstrip("/")
        self._pinned = str(config.extra.get("model_digest") or "").strip()
        self._verified: set[str] = set()

    async def _require_pinned_digest(self, model: str) -> None:
        """Fail closed when the local model no longer matches the pinned digest.

        Pulling by name (``llama3.1``) trusts whatever the registry served at that
        moment, so a poisoned or re-pushed tag silently becomes the model. A pinned
        ``extra: model_digest`` turns that into a mismatch error instead of silent use.
        Empty means "not pinned", which the deployment chose explicitly (see
        ``docs/model-providers.md``); we do not guess a digest from /api/tags for it,
        because reading the value from the same server we are trying to verify would
        prove nothing.
        """
        if not self._pinned or model in self._verified:
            return
        try:
            resp = await self._request("GET", f"{self._base}/api/tags")
        except httpx.HTTPError as exc:
            raise ProviderError("ollama digest check failed: daemon unreachable") from exc
        if resp.status_code >= 400:
            raise ProviderError(f"ollama digest check HTTP {resp.status_code}")
        try:
            models = resp.json().get("models") or []
        except (ValueError, AttributeError) as exc:
            raise ProviderError("ollama digest check: /api/tags is not a model list") from exc

        found = ""
        for item in models:
            if not isinstance(item, dict):
                continue
            names = {str(item.get("name") or ""), str(item.get("model") or "")}
            if model in names or f"{model}:latest" in names:
                found = str(item.get("digest") or "")
                break
        if not found:
            raise ProviderError(
                f"ollama model {model!r} not found; cannot verify the pinned digest"
            )
        if found != self._pinned:
            # Digests are public identifiers, not credentials: no prompt, no body.
            raise ProviderError(
                f"ollama model digest mismatch for {model!r}: pinned {self._pinned}, found {found}"
            )
        self._verified.add(model)

    def _messages(self, request: ChatRequest) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in request.messages:
            if isinstance(m.content, str):
                out.append({"role": m.role, "content": m.content})
                continue
            text_parts: list[str] = []
            images: list[str] = []
            for part in m.content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    text_parts.append(str(part.get("text", "")))
                elif part.get("type") == "image_url":
                    url = ""
                    iu = part.get("image_url")
                    if isinstance(iu, dict):
                        url = str(iu.get("url", ""))
                    elif isinstance(iu, str):
                        url = iu
                    if url.startswith("data:"):
                        images.append(url.partition(",")[2])
            payload: dict[str, Any] = {"role": m.role, "content": "".join(text_parts)}
            if images:
                payload["images"] = images
            out.append(payload)
        return out

    async def chat(self, request: ChatRequest) -> ChatResponse:
        model = request.model or self.config.model or "llama3.1"
        await self._require_pinned_digest(model)
        payload = {
            "model": model,
            "messages": self._messages(request),
            "stream": False,
            "options": {"temperature": request.temperature, "num_predict": request.max_tokens},
        }
        url = f"{self._base}/api/chat"

        async def attempt() -> dict[str, Any]:
            resp = await self._request("POST", url, json=payload)
            if resp.status_code >= 400:
                raise ProviderError(
                    f"ollama HTTP {resp.status_code}",
                    status=resp.status_code,
                    retry_after=retry_after_of(resp),
                )
            return resp.json()

        try:
            data = await self._with_retry(attempt, what="chat")
        except ProviderError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(f"ollama request failed: {exc}") from exc

        message = data.get("message") or {}
        return ChatResponse(
            content=str(message.get("content", "")),
            model=str(data.get("model", "")),
            prompt_tokens=int(data.get("prompt_eval_count", 0) or 0),
            completion_tokens=int(data.get("eval_count", 0) or 0),
            finish_reason=str(data.get("done_reason", "")),
            provider=self.id,
            raw=data,
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[str]:
        import json

        model = request.model or self.config.model or "llama3.1"
        await self._require_pinned_digest(model)
        payload = {
            "model": model,
            "messages": self._messages(request),
            "stream": True,
            "options": {"temperature": request.temperature, "num_predict": request.max_tokens},
        }
        url = f"{self._base}/api/chat"

        async with outbound_client() as client:
            try:
                stream_ctx = client.stream("POST", url, json=payload, timeout=self._timeout())
                resp = await stream_ctx.__aenter__()
            except httpx.HTTPError as exc:
                raise ProviderError(f"ollama stream failed: {exc}") from exc

            try:
                if resp.status_code >= 400:
                    # Status only (S-MSG-05): the body can echo the prompt or another
                    # tenant's data, and last_error is member-readable. Capped drain:
                    # the body's size is the server's choice (S-MSG-11).
                    await drain_capped(resp)
                    raise ProviderError(
                        f"ollama stream HTTP {resp.status_code}",
                        status=resp.status_code,
                        retry_after=retry_after_of(resp),
                    )
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    piece = (obj.get("message") or {}).get("content")
                    if piece:
                        yield str(piece)
                    if obj.get("done"):
                        break
            except httpx.HTTPError as exc:
                raise ProviderError(f"ollama stream failed: {exc}") from exc
            finally:
                await resp.aclose()
                await stream_ctx.__aexit__(None, None, None)
