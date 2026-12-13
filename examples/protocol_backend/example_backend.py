"""A runnable ``ProtocolBackend`` skeleton for a personal-account end.

This module is deliberately **not** a protocol implementation: it contains no login, no
signing service, no device fingerprint and no third-party runtime. It is the shape an
operator fills in after deciding how their own account speaks to QQ — the contract
(`docs/protocol-contract.md`) is the half this repository owns, and this file is the
seam where that half meets theirs.

Run it with the deployable end:

    SOAPBOT_PROTOCOL_TOKEN=... \\
      python -m soapbot.protocol.end_service --port 6701 \\
      --backend examples.protocol_backend.example_backend:ExampleBackend

Then run the conformance suite against it (same command the CI uses):

    python scripts/check_protocol_conformance.py \\
      --url ws://127.0.0.1:6701/v1 --token "$SOAPBOT_PROTOCOL_TOKEN"

What to replace
---------------
* :class:`ExamplePlatform` — the in-memory stand-in. Put the client library of the
  operator's own choice here; keep it in this process, never in the bot host.
* :meth:`ExampleBackend.on_platform_event` — call it from that client's event callback
  and translate the event into the contract's segments. ``publish_message`` validates
  the segments and maintains ``seq``; image/record/file may only carry ``url`` or
  ``base64``.
* The capability set — advertise only what the platform half actually implements. A
  segment type that is advertised but not implemented becomes a peer-side failure.

What must stay true (checked by the conformance suite, not by prose)
-------------------------------------------------------------------
* no capability without an implementation;
* no host paths in segments (``publish_message`` rejects them);
* ``send_message`` returns the platform message id as a string;
* the four action methods return the shapes the contract documents.

Do not import the bot's plugin system here: this process faces QQ and the bot at the
same time, and a plugin loaded here would sit on the trusted side of that boundary.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

from soapbot.protocol.contract import WireCapability
from soapbot.protocol.end_service import ProtocolBackend, ProtocolEndService


class ExamplePlatform:
    """In-memory stand-in for the operator's platform client.

    Every method here is a place where a real client would make a network call. The
    class exists so the backend can be exercised end to end before any account is
    involved — and so the shape of the four contract calls is visible in one file.
    """

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, scene: str, target: str, segments: list[dict[str, Any]], reply_to: str) -> str:
        # A real client returns the platform's message id here. The contract only says
        # "a non-empty string"; the conformance suite checks exactly that.
        message_id = f"example-{next(self._ids)}"
        self.sent.append(
            {
                "scene": scene,
                "target": target,
                "segments": segments,
                "reply_to": reply_to,
                "message_id": message_id,
            }
        )
        return message_id

    async def login_info(self) -> dict[str, Any]:
        return {"user_id": "10000", "nickname": "example-end"}

    async def group_info(self, group_id: str) -> dict[str, Any]:
        return {"group_id": group_id, "name": f"example group {group_id}", "member_count": 0}

    async def member_info(self, group_id: str, user_id: str) -> dict[str, Any]:
        return {"group_id": group_id, "user_id": user_id, "nickname": f"example member {user_id}"}

    async def close(self) -> None:
        self.closed = True


class ExampleBackend(ProtocolBackend):
    """The four contract methods, wired to :class:`ExamplePlatform`.

    Capabilities match the stand-in: text events and text sends, plus the three read
    actions. Advertise image/at/reply/record/file only once the real client can carry
    them — an advertised-but-unimplemented segment type fails at the peer.
    """

    capabilities = frozenset(
        {
            WireCapability.EVENTS_GROUP.value,
            WireCapability.EVENTS_PRIVATE.value,
            WireCapability.SEND_TEXT.value,
            WireCapability.GET_LOGIN_INFO.value,
            WireCapability.GET_GROUP_INFO.value,
            WireCapability.GET_GROUP_MEMBER_INFO.value,
        }
    )

    def __init__(self, platform: ExamplePlatform | None = None) -> None:
        self.platform = platform or ExamplePlatform()
        self._end: ProtocolEndService | None = None

    async def start(self, end: ProtocolEndService) -> None:
        # Keeping ``end`` is how inbound events reach the bot. The service owns seq and
        # the outbound queue; the backend never writes to the socket itself.
        self._end = end

    async def stop(self) -> None:
        await self.platform.close()

    async def send_message(
        self,
        *,
        scene: str,
        target: str,
        segments: list[dict[str, Any]],
        reply_to: str,
    ) -> str:
        # ``segments`` arrives already contract-validated: url/base64 only, no host
        # paths, bounded lengths. Do not "fix" them here — reject instead.
        return await self.platform.send(scene, target, segments, reply_to)

    async def get_login_info(self) -> dict[str, Any]:
        return await self.platform.login_info()

    async def get_group_info(self, group_id: str) -> dict[str, Any]:
        return await self.platform.group_info(group_id)

    async def get_group_member_info(self, group_id: str, user_id: str) -> dict[str, Any]:
        return await self.platform.member_info(group_id, user_id)

    async def on_platform_event(
        self,
        *,
        scene: str,
        sender_id: str,
        sender_name: str,
        text: str,
        group_id: str = "",
        message_id: str = "",
    ) -> None:
        """Translate one platform event into the contract and publish it.

        Call this from the real client's callback. ``publish_message`` re-validates the
        segments and assigns ``seq``; keep the translation mechanical — no model, no
        prompt, no instruction interpretation on this side of the boundary.
        """
        if self._end is None:
            raise RuntimeError("on_platform_event called before start()")
        await self._end.publish_message(
            scene=scene,  # "group" or "private"
            group_id=group_id,
            sender_id=sender_id,
            sender_name=sender_name,
            message_id=message_id,
            segments=[{"type": "text", "text": text[:4000]}],
        )


async def _demo() -> None:
    """Offline demo: exercise the four contract calls; no account, port or client.

    ``publish_message`` deliberately stays out of it: the service refuses to queue an
    event when no client is connected, which is the correct behaviour and not something
    a demo should paper over. ``on_platform_event`` shows the translation to copy.
    """
    backend = ExampleBackend()
    service = ProtocolEndService(token="demo", backend=backend, port=0)
    await backend.start(service)
    sent = await backend.send_message(
        scene="group", target="1", segments=[{"type": "text", "text": "hi"}], reply_to=""
    )
    print("send_message ->", sent)
    print("login info ->", await backend.get_login_info())
    await backend.stop()
    print("stopped; platform closed =", backend.platform.closed)


if __name__ == "__main__":
    asyncio.run(_demo())
