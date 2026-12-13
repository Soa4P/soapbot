"""The protocol-backend example must stay runnable and contract-shaped.

It is what an operator copies before writing their own platform half, so the failure to
avoid is "the example in the docs no longer starts". These tests import it through the
same ``module:Class`` spec the service uses, exercise the four contract methods against a
fake end, and check the segment translation stays inside the contract.
"""

from __future__ import annotations

import importlib

import pytest

from soapbot.protocol.contract import KNOWN_CAPABILITIES
from soapbot.protocol.end_service import ProtocolBackend, _load_backend

MODULE = "examples.protocol_backend.example_backend"


class _FakeEnd:
    def __init__(self) -> None:
        self.published: list[dict] = []

    async def publish_message(self, **kwargs) -> None:
        self.published.append(kwargs)


def test_the_service_loads_the_example_by_its_documented_spec() -> None:
    backend = _load_backend(f"{MODULE}:ExampleBackend")

    assert isinstance(backend, ProtocolBackend)
    assert backend.capabilities <= KNOWN_CAPABILITIES


@pytest.mark.asyncio
async def test_the_four_contract_methods_return_the_documented_shapes() -> None:
    module = importlib.import_module(MODULE)
    backend = module.ExampleBackend()
    end = _FakeEnd()
    await backend.start(end)

    message_id = await backend.send_message(
        scene="group", target="1", segments=[{"type": "text", "text": "hi"}], reply_to=""
    )
    assert isinstance(message_id, str) and message_id
    assert (await backend.get_login_info())["user_id"]
    assert (await backend.get_group_info("1"))["group_id"] == "1"
    assert (await backend.get_group_member_info("1", "2"))["user_id"] == "2"

    await backend.on_platform_event(
        scene="group", group_id="1", sender_id="2", sender_name="somebody", text="hello"
    )
    assert end.published, "the example must publish through the end, not write the socket"
    assert end.published[-1]["segments"] == [{"type": "text", "text": "hello"}]

    await backend.stop()
    assert backend.platform.closed is True


@pytest.mark.asyncio
async def test_publishing_before_start_is_refused() -> None:
    module = importlib.import_module(MODULE)
    backend = module.ExampleBackend()

    with pytest.raises(RuntimeError, match="start"):
        await backend.on_platform_event(
            scene="group", group_id="1", sender_id="2", sender_name="x", text="hi"
        )


def test_the_capabilities_do_not_promise_what_the_example_cannot_send() -> None:
    module = importlib.import_module(MODULE)
    caps = module.ExampleBackend.capabilities

    # The stand-in only sends text; advertising richer segments would fail at the peer.
    assert "send.text" in caps
    assert {"send.image", "send.at", "send.reply", "send.record", "send.file"} & caps == set()


@pytest.mark.asyncio
async def test_the_documented_demo_runs_without_a_client(capsys) -> None:
    """`python example_backend.py` is in the README; it must not crash on publish.

    Publishing requires a connected client (the service refuses otherwise), so the demo
    exercises the four calls and leaves the translation to ``on_platform_event``.
    """
    module = importlib.import_module(MODULE)

    await module._demo()

    out = capsys.readouterr().out
    assert "send_message -> example-" in out
    assert "stopped" in out
