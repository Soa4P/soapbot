"""Reference protocol end for soapbot.protocol v1.

Two jobs:

* **Test fixture.** :class:`ReferenceProtocolEnd` runs the deployable end from
  :mod:`soapbot.protocol.end_service` with an in-memory backend, on an ephemeral
  loopback port. It exposes ``push_group_message`` / ``push_private_message`` so
  adapter tests and end-to-end pipeline tests have a real peer instead of a stub.
* **Scaffold.** :class:`ReferenceBackend` is the smallest possible
  :class:`~soapbot.protocol.end_service.ProtocolBackend`: it implements the four
  platform methods over an in-memory dictionary and nothing else. A real backend
  replaces those methods with a login and a platform client; the protocol half does
  not change.

It never connects to anything itself: no outbound sockets, no credentials, no
filesystem writes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from dataclasses import dataclass, field
from typing import Any

from soapbot.core.message import MessageSegment
from soapbot.protocol import contract
from soapbot.protocol.end_service import ProtocolBackend, ProtocolEndService

logger = logging.getLogger(__name__)


@dataclass
class _SentMessage:
    scene: str
    target: str
    segments: list[dict[str, Any]]
    reply_to: str = ""

    def text(self) -> str:
        return "".join(
            str(item.get("text", "")) for item in self.segments if item.get("type") == "text"
        )


@dataclass
class ReferenceBackend(ProtocolBackend):
    """In-memory platform backend: no login, no network, full v1 surface."""

    self_id: str = "10000"
    nickname: str = "reference-end"
    sent_messages: list[_SentMessage] = field(default_factory=list)
    _end: ProtocolEndService | None = None

    async def start(self, end: ProtocolEndService) -> None:
        self._end = end
        if not end.self_id:
            end.self_id = self.self_id
        if not end.nickname:
            end.nickname = self.nickname

    async def send_message(
        self,
        *,
        scene: str,
        target: str,
        segments: list[dict[str, Any]],
        reply_to: str,
    ) -> str:
        message_id = f"ref-{len(self.sent_messages) + 1}"
        self.sent_messages.append(
            _SentMessage(scene=scene, target=target, segments=segments, reply_to=reply_to)
        )
        return message_id

    async def get_login_info(self) -> dict[str, Any]:
        return {"user_id": self.self_id, "nickname": self.nickname}

    async def get_group_info(self, group_id: str) -> dict[str, Any]:
        return {"group_id": group_id, "name": "reference group", "member_count": 3}

    async def get_group_member_info(self, group_id: str, user_id: str) -> dict[str, Any]:
        return {"group_id": group_id, "user_id": user_id, "nickname": "member", "role": "member"}

    def last_sent_text(self) -> str:
        return self.sent_messages[-1].text() if self.sent_messages else ""


@dataclass
class ReferenceProtocolEnd:
    """Fixture-friendly wrapper around the deployable end + reference backend."""

    token: str
    self_id: str = "10000"
    nickname: str = "reference-end"
    host: str = "127.0.0.1"
    port: int = 0
    heartbeat_interval: float = 0.0
    """Seconds between heartbeats; 0 disables them (tests drive frames explicitly)."""

    backend: ReferenceBackend = field(init=False)
    service: ProtocolEndService = field(init=False)

    def __post_init__(self) -> None:
        self.backend = ReferenceBackend(self_id=self.self_id, nickname=self.nickname)
        self.service = ProtocolEndService(
            token=self.token,
            backend=self.backend,
            host=self.host,
            port=self.port,
            self_id=self.self_id,
            nickname=self.nickname,
            heartbeat_interval=self.heartbeat_interval,
        )

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        await self.service.start()
        self.port = self.service.port

    @property
    def url(self) -> str:
        return self.service.url

    async def wait_connected(self, timeout: float = 5.0) -> None:
        await self.service.wait_connected(timeout=timeout)

    async def stop(self) -> None:
        await self.service.stop()

    @property
    def sent_messages(self) -> list[_SentMessage]:
        return self.backend.sent_messages

    @property
    def received_actions(self) -> list[dict[str, Any]]:
        return self.service.received_actions

    @property
    def rejected_auth(self) -> int:
        return self.service.rejected_auth

    def last_sent_text(self) -> str:
        return self.backend.last_sent_text()

    # ---------------------------------------------------------------- event push
    async def _push(self, payload: dict[str, Any]) -> None:
        await self.service.send_raw(payload)

    async def push_group_message(
        self,
        text: str,
        *,
        group_id: str = "123456",
        user_id: str = "20001",
        nickname: str = "tester",
        role: str = "member",
        message_id: str = "",
        mention_self: bool = False,
        segments: list[Any] | None = None,
    ) -> int:
        built: list[MessageSegment] = []
        if segments is None:
            if mention_self:
                built.append(MessageSegment.at(self.service.self_id))
            built.append(MessageSegment.text(text))
        else:
            built.extend(segments)
        return await self.service.publish_message(
            scene="group",
            sender_id=user_id,
            sender_name=nickname,
            sender_role=role,
            group_id=group_id,
            group_name="reference group",
            message_id=message_id,
            segments=contract.segments_to_wire(built),
        )

    async def push_private_message(
        self,
        text: str,
        *,
        user_id: str = "20001",
        nickname: str = "tester",
        message_id: str = "",
    ) -> int:
        return await self.service.publish_message(
            scene="private",
            sender_id=user_id,
            sender_name=nickname,
            message_id=message_id,
            segments=contract.segments_to_wire([MessageSegment.text(text)]),
        )

    async def push_heartbeat(self) -> int:
        return await self.service.publish_heartbeat()


# ------------------------------------------------------------------------- CLI
async def _serve_forever(end: ReferenceProtocolEnd) -> None:
    await end.start()
    print(f"listening on {end.url}")
    try:
        await asyncio.Event().wait()
    finally:
        await end.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a soapbot protocol v1 reference end.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6701)
    parser.add_argument(
        "--token",
        default=os.environ.get("SOAPBOT_PROTOCOL_TOKEN", ""),
        help="shared bearer token (or SOAPBOT_PROTOCOL_TOKEN)",
    )
    parser.add_argument("--self-id", default="10000")
    parser.add_argument("--nickname", default="reference-end")
    args = parser.parse_args(argv)
    if not args.token:
        print("--token (or SOAPBOT_PROTOCOL_TOKEN) is required", file=sys.stderr)
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    end = ReferenceProtocolEnd(
        token=args.token,
        self_id=args.self_id,
        nickname=args.nickname,
        host=args.host,
        port=args.port,
    )
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve_forever(end))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
