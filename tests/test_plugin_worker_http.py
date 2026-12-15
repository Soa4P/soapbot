"""Isolated plugin HTTP: signature parity, bytes transport and denial handling.

Pins the defects from S-PLUG-12 and the S-01/S-04 retest:

* ``http.request`` was routed to a router constructed with ``http_client=None``, so
  an approved ``http`` capability always failed with "host has no http client".
* Even with a client, the handler called ``client.request``. ``SafeHttpClient`` only
  has ``fetch`` — the surface could never have worked.
* The worker façade's ``fetch`` took ``(method, url)`` and returned text, while the
  in-process API takes ``fetch(url, *, method="GET", ...)`` and returns
  ``(status, bytes)``. Binary bodies travel base64-encoded both ways.
* An unknown surface raised ``TypeError`` instead of a typed capability denial.

The façade lives inside ``supervisor._CHILD_WORKER`` (a source string executed by a
fresh ``-I`` interpreter), so its *shape* is pinned by source assertions and its
*behaviour* by a real worker round-trip.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest

from soapbot.plugins import supervisor
from soapbot.plugins.dispatch import PluginManager
from soapbot.plugins.loader import PluginLoader
from soapbot.plugins.sandbox import (
    Capability,
    CapabilityDeniedError,
    CapabilityGrant,
    CapabilityGuard,
    SafeHttpClient,
)
from soapbot.plugins.supervisor import PluginSupervisor
from soapbot.plugins.surfaces import SurfaceRouter, UnknownSurfaceError
from soapbot.security.audit import AuditLog

HTTP = Capability.HTTP


def _guard(*caps: Capability) -> CapabilityGuard:
    grant = CapabilityGrant(
        plugin="http-demo", declared=frozenset(caps), approved=frozenset(caps)
    )
    return CapabilityGuard(grant, audit=None)


class _FakeHttp:
    """Stands in for ``SafeHttpClient`` with its real signature; returns bytes."""

    def __init__(self, *, status: int = 200, body: bytes = b"ok") -> None:
        self.status = status
        self.body = body
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def fetch(self, url, *, method="GET", headers=None, body=None, timeout=None):
        self.calls.append(
            (url, method, {"headers": headers, "body": body, "timeout": timeout})
        )
        return self.status, self.body


async def test_the_http_surface_calls_fetch_and_returns_bytes() -> None:
    client = _FakeHttp(body="héllo".encode())
    router = SurfaceRouter(guard=_guard(HTTP), plugin="http-demo", http_client=client)

    result = await router.dispatch(
        "http.request",
        {
            "method": "get",
            "url": "https://example.com/x",
            "kwargs": {"headers": {"accept": "text/plain"}, "timeout": "3"},
        },
        caller=None,
    )

    assert result["status"] == 200
    assert base64.b64decode(result["body_b64"]) == "héllo".encode()
    url, method, kwargs = client.calls[0]
    assert (url, method) == ("https://example.com/x", "get")
    assert kwargs["headers"] == {"accept": "text/plain"}
    assert kwargs["timeout"] == 3.0
    assert kwargs["body"] is None


async def test_the_http_surface_accepts_binary_request_and_response() -> None:
    image = b"\x89PNG\r\n\x1a\n\xff\x00\xfe"
    client = _FakeHttp(body=image)
    router = SurfaceRouter(guard=_guard(HTTP), plugin="http-demo", http_client=client)

    result = await router.dispatch(
        "http.request",
        {
            "method": "POST",
            "url": "https://example.com/img",
            "kwargs": {"body_b64": base64.b64encode(b"\x00\xff").decode("ascii")},
        },
        caller=None,
    )

    assert base64.b64decode(result["body_b64"]) == image
    assert client.calls[0][2]["body"] == b"\x00\xff"


async def test_the_http_surface_still_accepts_the_positional_shape() -> None:
    """Worker plugins written against the old ``ctx.http("GET", url)`` keep working."""
    client = _FakeHttp()
    router = SurfaceRouter(guard=_guard(HTTP), plugin="http-demo", http_client=client)

    result = await router.dispatch(
        "http.request",
        {"args": ["POST", "https://example.com/y"], "kwargs": {"body": "x"}},
        caller=None,
    )

    assert result["status"] == 200
    assert base64.b64decode(result["body_b64"]) == b"ok"
    assert client.calls[0][:2] == ("https://example.com/y", "POST")
    assert client.calls[0][2]["body"] == b"x"


async def test_the_http_surface_caps_oversized_responses_by_bytes() -> None:
    oversized = b"y" * (SafeHttpClient.MAX_RESPONSE_BYTES + 123)
    client = _FakeHttp(body=oversized)
    router = SurfaceRouter(guard=_guard(HTTP), plugin="http-demo", http_client=client)

    result = await router.dispatch(
        "http.request",
        {"method": "GET", "url": "https://example.com/long"},
        caller=None,
    )

    decoded = base64.b64decode(result["body_b64"])
    assert len(decoded) == SafeHttpClient.MAX_RESPONSE_BYTES
    assert decoded == b"y" * SafeHttpClient.MAX_RESPONSE_BYTES


async def test_unknown_surface_raises_a_typed_denial_and_is_audited() -> None:
    audit = AuditLog()
    router = SurfaceRouter(
        guard=_guard(HTTP), plugin="http-demo", http_client=None, audit=audit
    )

    with pytest.raises(UnknownSurfaceError) as caught:
        await router.dispatch("no.such.surface", {}, caller=None)

    assert isinstance(caught.value, CapabilityDeniedError)
    assert caught.value.plugin == "http-demo"
    assert caught.value.capability is None
    assert "no.such.surface" in caught.value.reason
    entries = audit.recent(kind="plugin")
    assert entries and entries[-1]["action"] == "surface:no.such.surface"
    assert entries[-1]["outcome"] == "deny"


async def test_the_http_surface_refuses_without_the_capability() -> None:
    client = _FakeHttp()
    router = SurfaceRouter(guard=_guard(), plugin="http-demo", http_client=client)

    with pytest.raises(CapabilityDeniedError) as caught:
        await router.dispatch(
            "http.request", {"method": "GET", "url": "https://example.com"}, caller=None
        )
    assert "http" in str(caught.value).lower()
    assert client.calls == [], "a denied request must never reach the network"


def test_attach_surface_router_installs_a_client() -> None:
    """The wiring bug was at construction: assert the router owns a client."""
    manager = SimpleNamespace(
        loader=SimpleNamespace(audit=None),
        supervisor=SimpleNamespace(),
        _dispatch_surface=lambda *args, **kwargs: None,
    )

    PluginManager.attach_surface_router(
        manager, "http-demo", guard=_guard(HTTP), ledger=None
    )

    router = manager._surfaces["http-demo"]
    assert router._http is not None


def test_the_worker_facades_are_properties_like_the_in_process_context() -> None:
    """Shape check: the child source is not importable, but it is inspectable."""
    source = supervisor._CHILD_WORKER
    assert "    @property\n    def http(self):" in source, (
        "ctx.http must be a property; a method breaks ctx.http.fetch() in isolated mode"
    )
    assert "    @property\n    def bilibili(self):" in source, (
        "ctx.bilibili must be a property; a method breaks ctx.bilibili.get_json()"
    )
    assert "async def http(self, *args, **kwargs)" not in source
    assert "async def fetch(self, url, *legacy, method=None" in source, (
        "worker fetch must match the in-process fetch(url, *, method=...) signature"
    )
    assert "body_b64" in source, "binary request/response bytes must survive JSON frames"
    assert "reply.get(\"images\")" in source, (
        "observe_images must unwrap the frame envelope to the in-process list shape"
    )


# ---------------------------------------------------------------- real worker


MANIFEST = """\
name: http-probe
version: 1.0.0
entry: main:HttpProbe
description: "isolated HTTP surface regression"
capabilities:
  - command
  - http
min_host_version: "0.1.0"
"""

MAIN = '''\
from soapbot.plugins.base import Plugin


class HttpProbe(Plugin):
    def setup(self, ctx):
        @ctx.command("httpprobe", description="probe", usage="/httpprobe")
        async def probe(caller, args):
            method = args[0] if args else "GET"
            body = bytes.fromhex(args[1]) if len(args) > 1 else None
            status, payload = await ctx.http.fetch(
                "https://example.com/probe",
                method=method,
                headers={"accept": "*/*"},
                body=body,
                timeout=2,
            )
            return {
                "status": status,
                "length": len(payload),
                "head": payload[:8].hex(),
                "tail": payload[-8:].hex(),
            }
'''


@pytest.fixture()
def worker_host(tmp_path):
    plugins = tmp_path / "plugins"
    (plugins / "http-probe").mkdir(parents=True)
    (plugins / "http-probe" / "plugin.yaml").write_text(
        MANIFEST, encoding="utf-8"
    )
    (plugins / "http-probe" / "main.py").write_text(MAIN, encoding="utf-8")
    supervisor_obj = PluginSupervisor()
    loader = PluginLoader(
        plugins_dir=plugins,
        audit=AuditLog(),
        supervisor=supervisor_obj,
        allow_untrusted=True,
    )
    manager = PluginManager(loader)
    manager.install_isolation(supervisor=supervisor_obj)
    yield loader, manager
    # stop_all is async; the fixture cannot await, so the test stops it explicitly.


async def test_an_isolated_plugin_reaches_the_host_http_surface(worker_host) -> None:
    loader, manager = worker_host
    manifest = next(m for m in loader.discover().found)
    loader.approve_from_manifest(manifest)
    loaded = await loader.load(manifest.name, force=True)
    try:
        # Replace the client *after* load: the point is that the router has one and
        # that the worker's frame reaches it, not that the network answers.
        client = _FakeHttp(body=b"from-the-host")
        router = manager._surfaces[manifest.name]
        assert router._http is not None, "the router must have been built with a client"
        router._http = client

        from soapbot.plugins.context import CallerContext

        caller = CallerContext(
            user_id="u1",
            display_name="Invoker",
            role="member",
            session_key="qq:group:42",
            scene="group",
            group_id="42",
        )

        text = b"from-the-host"
        out = await loaded.worker.invoke("httpprobe", caller=caller, args=[])
        assert out == {
            "status": 200,
            "length": len(text),
            "head": text[:8].hex(),
            "tail": text[-8:].hex(),
        }
        assert client.calls[0][:2] == ("https://example.com/probe", "GET")
        assert client.calls[0][2]["body"] is None
        assert client.calls[0][2]["timeout"] == 2.0

        # Binary image response and binary request body, with keyword method.
        image = b"\x89PNG\r\n\x1a\n\xff\x00\xfe"
        client.body = image
        out = await loaded.worker.invoke(
            "httpprobe", caller=caller, args=["POST", "00ff"]
        )
        assert out == {
            "status": 200,
            "length": len(image),
            "head": image[:8].hex(),
            "tail": image[-8:].hex(),
        }
        assert client.calls[1][:2] == ("https://example.com/probe", "POST")
        assert client.calls[1][2]["body"] == b"\x00\xff"

        # Long response is capped by bytes, not truncated at 8,000 characters.
        limit = SafeHttpClient.MAX_RESPONSE_BYTES
        client.body = b"z" * (limit + 50)
        out = await loaded.worker.invoke("httpprobe", caller=caller, args=[])
        assert out["length"] == limit
        assert out["head"] == (b"z" * 8).hex()
        assert out["tail"] == (b"z" * 8).hex()
    finally:
        await loader.supervisor.stop_all()
