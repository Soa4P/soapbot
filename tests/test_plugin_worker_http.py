"""S-PLUG-12: the isolated HTTP surface is wired and the worker façades match.

Three separate defects are pinned here:

* ``http.request`` was routed to a router constructed with ``http_client=None``, so
  an approved ``http`` capability always failed with "host has no http client".
* Even with a client, the handler called ``client.request``. ``SafeHttpClient`` only
  has ``fetch`` — the surface could never have worked.
* The worker façade exposed ``ctx.http`` and ``ctx.bilibili`` as *methods* while the
  in-process context exposes them as *properties*, so the spelling that works in one
  mode failed in the other (``ctx.http.fetch`` / ``ctx.bilibili.get_json``).

The façade lives inside ``supervisor._CHILD_WORKER`` (a source string executed by a
fresh ``-I`` interpreter), so its *shape* is pinned by source assertions and its
*behaviour* by a real worker round-trip.
"""

from __future__ import annotations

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
)
from soapbot.plugins.supervisor import PluginSupervisor
from soapbot.plugins.surfaces import SurfaceRouter
from soapbot.security.audit import AuditLog

HTTP = Capability.HTTP


def _guard(*caps: Capability) -> CapabilityGuard:
    grant = CapabilityGrant(
        plugin="http-demo", declared=frozenset(caps), approved=frozenset(caps)
    )
    return CapabilityGuard(grant, audit=None)


class _FakeHttp:
    """Stands in for ``SafeHttpClient``: records the call, returns bytes."""

    def __init__(self, *, status: int = 200, body: bytes = b"ok") -> None:
        self.status = status
        self.body = body
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def fetch(self, method, url, *, headers=None, body=None, timeout=None):
        self.calls.append(
            (method, url, {"headers": headers, "body": body, "timeout": timeout})
        )
        return self.status, self.body


async def test_the_http_surface_calls_fetch_and_returns_text() -> None:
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

    assert result == {"status": 200, "text": "héllo"}
    method, url, kwargs = client.calls[0]
    assert (method, url) == ("get", "https://example.com/x")
    assert kwargs["headers"] == {"accept": "text/plain"}
    assert kwargs["timeout"] == 3.0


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
    assert client.calls[0][:2] == ("POST", "https://example.com/y")
    assert client.calls[0][2]["body"] == "x"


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
            result = await ctx.http.fetch(
                "GET", "https://example.com/probe", headers={"accept": "text/plain"}
            )
            return {"status": result["status"], "text": result["text"]}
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

        out = await loaded.worker.invoke(
            "httpprobe",
            caller=CallerContext(
                user_id="u1",
                display_name="Invoker",
                role="member",
                session_key="qq:group:42",
                scene="group",
                group_id="42",
            ),
            args=[],
        )
        assert out == {"status": 200, "text": "from-the-host"}
        assert client.calls[0][:2] == ("GET", "https://example.com/probe")
    finally:
        await loader.supervisor.stop_all()
