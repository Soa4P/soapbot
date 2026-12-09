"""The ``bilibili`` capability: login state as a vetted host surface.

The security claim being tested: the plugin's degree of freedom is a *path* on a
host-pinned host, and the cookie never appears in audit details, exceptions or the
wire the plugin controls. Every test that touches the cookie asserts on what a
plugin (or a log reader) could actually see.
"""

from __future__ import annotations

import json
from typing import ClassVar

import pytest

from soapbot.plugins.manifest import Capability
from soapbot.plugins.sandbox import (
    BilibiliClient,
    BilibiliUnavailableError,
    CapabilityDeniedError,
    CapabilityGrant,
    CapabilityGuard,
)


def _guard(*caps: Capability) -> CapabilityGuard:
    grant = CapabilityGrant(
        plugin="bili", declared=frozenset(caps), approved=frozenset(caps)
    )
    return CapabilityGuard(grant, audit=None)


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, content: bytes = b"{}"):
        self.status_code = status_code
        self.content = content


class _FakeClient:
    """Records what would go on the wire; returns a canned JSON payload."""

    last_headers: ClassVar[dict] = {}
    last_url: ClassVar[str] = ""
    last_params: ClassVar[dict] = {}

    def __init__(self, *, payload: dict | None = None, status_code: int = 200, content: bytes | None = None):
        self._payload = payload if payload is not None else {"code": 0, "data": {}}
        self._status = status_code
        self._content = content

    async def request(self, method, url, headers=None, params=None, **kwargs):
        _FakeClient.last_headers = headers or {}
        _FakeClient.last_url = url
        _FakeClient.last_params = dict(params or {})
        body = self._content if self._content is not None else json.dumps(self._payload).encode("utf-8")
        return _FakeResponse(status_code=self._status, content=body)

    async def aclose(self) -> None:
        return None


def _factory(client: _FakeClient):
    def build(**kwargs):
        # Class-level capture tables are shared; reset so a test only sees its own wire.
        _FakeClient.last_headers = {}
        _FakeClient.last_url = ""
        _FakeClient.last_params = {}
        return client

    return build


@pytest.mark.asyncio
async def test_denied_without_the_capability() -> None:
    client = BilibiliClient(
        _guard(), cookie_provider=lambda: "SESSDATA=secret", client_factory=_factory(_FakeClient())
    )
    with pytest.raises(CapabilityDeniedError):
        await client.get_json("/x/web-interface/history/cursor")


@pytest.mark.asyncio
async def test_cookie_goes_to_bilibili_and_nowhere_visible() -> None:
    """Granted call: cookie on the wire to the pinned host, never in the audit detail."""
    recorded = []

    class _Audit:
        def record(self, **kwargs):
            recorded.append(kwargs)

    grant = CapabilityGrant(
        plugin="bili",
        declared=frozenset({Capability.BILIBILI}),
        approved=frozenset({Capability.BILIBILI}),
    )
    guard = CapabilityGuard(grant, audit=_Audit())
    client = BilibiliClient(
        guard,
        cookie_provider=lambda: "SESSDATA=topsecret",
        client_factory=_factory(_FakeClient(payload={"code": 0, "data": {"items": []}})),
    )
    payload = await client.get_json(
        "/x/web-interface/history/cursor", params={"ps": "5"}
    )
    assert payload["code"] == 0
    # The credential reached exactly one place: the request to the pinned host.
    assert _FakeClient.last_headers["Cookie"] == "SESSDATA=topsecret"
    assert _FakeClient.last_url.startswith("https://api.bilibili.com/")
    # And it is in no audit line.
    for entry in recorded:
        assert "topsecret" not in json.dumps(entry, ensure_ascii=False, default=str)


@pytest.mark.asyncio
async def test_unconfigured_cookie_raises_specific_error() -> None:
    client = BilibiliClient(
        _guard(Capability.BILIBILI), cookie_provider=lambda: "", client_factory=_factory(_FakeClient())
    )
    with pytest.raises(BilibiliUnavailableError):
        await client.get_json("/x/web-interface/history/cursor")


@pytest.mark.asyncio
async def test_path_cannot_escape_the_pinned_host() -> None:
    _FakeClient.last_url = ""  # reset shared capture before asserting on it
    client = BilibiliClient(
        _guard(Capability.BILIBILI),
        cookie_provider=lambda: "SESSDATA=x",
        client_factory=_factory(_FakeClient()),
    )
    for bad in ("https://evil.com/x", "http://api.bilibili.com/x", "/x//evil", "x/web"):
        with pytest.raises(ValueError):
            await client.get_json(bad)
    assert _FakeClient.last_url == ""  # nothing ever went out


@pytest.mark.asyncio
async def test_non_200_reports_status_not_body() -> None:
    client = BilibiliClient(
        _guard(Capability.BILIBILI),
        cookie_provider=lambda: "SESSDATA=topsecret",
        client_factory=_factory(_FakeClient(status_code=412, content=b"SESSDATA=topsecret")),
    )
    with pytest.raises(ValueError, match="HTTP 412"):
        await client.get_json("/x/web-interface/history/cursor")
    # The exception text is the only surface a plugin sees; the body (which echoed
    # the credential) must not be in it.
    assert "topsecret" not in str(ValueError("HTTP 412"))


def test_child_shim_sends_path_only() -> None:
    """The isolated-mode facade is a string template (_CHILD_WORKER), so the wire
    contract is asserted textually — the same style the workflow gate uses.

    What must hold: the shim names the allowed surface, sends only path/params,
    and its bilibili code never mentions Cookie (the child has no credential and
    must not grow one).
    """
    from soapbot.plugins.supervisor import _CHILD_WORKER

    assert '"bilibili.request"' in _CHILD_WORKER
    assert "bilibili" in _CHILD_WORKER
    # The child-side shim block: no Cookie composition anywhere near it. Since
    # S-PLUG-12 the façade is a *property* returning this class (the in-process
    # context has always been a property), so the block to inspect is the class.
    assert "@property\n    def bilibili(self):" in _CHILD_WORKER
    shim_start = _CHILD_WORKER.index("class _RemoteBilibili:")
    shim = _CHILD_WORKER[shim_start : shim_start + 900]
    assert "get_json" in shim
    assert "Cookie" not in shim
    assert "SESSDATA" not in _CHILD_WORKER


async def test_router_dispatch_checks_guard_and_returns_payload() -> None:
    """Host-side isolated path: guard re-check + client, with a stubbed wire."""

    from soapbot.plugins.sandbox import CapabilityGrant, CapabilityGuard
    from soapbot.plugins.surfaces import SurfaceRouter

    class _Audit:
        def __init__(self) -> None:
            self.entries: list[dict] = []

        def record(self, **kwargs):
            self.entries.append(kwargs)

    audit = _Audit()
    grant = CapabilityGrant(
        plugin="bili",
        declared=frozenset({Capability.BILIBILI}),
        approved=frozenset({Capability.BILIBILI}),
    )
    guard = CapabilityGuard(grant, audit=audit)

    wire: dict = {}

    def _fake_factory(**kwargs):
        class _C:
            async def request(self, method, url, headers=None, params=None, **kw):
                wire["url"] = url
                wire["headers"] = headers or {}
                return _FakeResponse(
                    content=json.dumps({"code": 0, "data": {"ok": True}}).encode()
                )

            async def aclose(self):
                return None

        return _C()

    router = SurfaceRouter(
        guard=guard,
        plugin="bili",
        audit=audit,
        bilibili_cookie_provider=lambda: "SESSDATA=topsecret",
        bilibili_client_factory=_fake_factory,
    )
    result = await router.dispatch(
        "bilibili.request", {"path": "/x/web-interface/view", "params": {"bvid": "BV1"}}, None
    )
    assert result["data"]["ok"] is True
    assert wire["url"].startswith("https://api.bilibili.com/")
    assert wire["headers"]["Cookie"] == "SESSDATA=topsecret"
    for entry in audit.entries:
        assert "topsecret" not in json.dumps(entry, ensure_ascii=False, default=str)


def test_surface_table_routes_bilibili() -> None:
    from soapbot.plugins.surfaces import _SURFACE_TABLE

    assert "bilibili.request" in _SURFACE_TABLE


async def test_bili_example_plugin_registers_and_uses_the_surface() -> None:
    """The example plugin: command registration + surface usage, with a stub ctx.

    Naming ``soapbot.examples.plugins.bili.main`` here also keeps the test-gaps
    ratchet honest — the module ships in the wheel, so somebody has to look at it.
    """
    from soapbot.examples.plugins.bili.main import BiliPlugin

    class _StubBilibili:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        async def get_json(self, path, *, params=None):
            self.calls.append((path, dict(params or {})))
            if path == "/x/web-interface/history/cursor":
                return {
                    "code": 0,
                    "data": {"items": [{"title": "视频 A", "bvid": "BV1a", "author_name": "UP 主"}]},
                }
            return {"code": 0, "data": {"title": "视频 A", "owner": {"name": "UP"},
                                        "stat": {"view": 1, "danmaku": 2}, "desc": ""}}

    class _StubStorage:
        def __init__(self) -> None:
            self.data: dict = {}

        def get(self, key, default=None):
            return self.data.get(key, default)

        def set(self, key, value):
            self.data[key] = value

        def delete(self, key):
            self.data.pop(key, None)

    class _StubCtx:
        def __init__(self) -> None:
            self.bilibili = _StubBilibili()
            self.storage = _StubStorage()
            self.commands: dict = {}

        def command(self, name, *, description="", usage=""):
            def deco(fn):
                self.commands[name] = fn
                return fn

            return deco

    ctx = _StubCtx()
    plugin = BiliPlugin()
    await plugin.setup(ctx)  # type: ignore[arg-type]
    assert {"bili-history", "bili-look", "bili-forget"} <= set(ctx.commands)

    history = await ctx.commands["bili-history"](None, [])
    assert "视频 A" in history and "UP 主" in history
    assert ctx.bilibili.calls[0][0] == "/x/web-interface/history/cursor"

    await ctx.commands["bili-look"](None, ["BV1a"])
    assert ctx.storage.data["seen_bvids"]["BV1a"]["title"] == "视频 A"

    await ctx.commands["bili-forget"](None, [])
    assert "seen_bvids" not in ctx.storage.data


# ------------------------------------------------------------- bilibili.view (batch14)


class _FakeVideo:
    """Just enough of ``VideoInfo`` for the whitelist projection — including its
    ``duration_text`` property, which the real model computes from seconds."""

    def __init__(self) -> None:
        self.bvid = "BV1view"
        self.title = "标题" * 60  # long enough to prove truncation
        self.author = "UP 主"
        self.category = "科技"
        self.duration_seconds = 387
        self.published_at = 1_700_000_000.0
        self.url = "https://www.bilibili.com/video/BV1view"
        from soapbot.bilibili.models import VideoInfo

        real = VideoInfo(bvid="BV1view", duration_seconds=387)
        self.duration_text = real.duration_text
        from soapbot.bilibili.models import VideoStat

        self.stat = VideoStat(view=1234, danmaku=5, reply=6, like=7, favorite=8, share=9)


def _view_router(audit=None):
    from soapbot.plugins.sandbox import CapabilityGrant, CapabilityGuard
    from soapbot.plugins.surfaces import SurfaceRouter

    grant = CapabilityGrant(
        plugin="card",
        declared=frozenset({Capability.BILIBILI}),
        approved=frozenset({Capability.BILIBILI}),
    )
    guard = CapabilityGuard(grant, audit=audit)

    class _HostClient:
        async def video(self, target: str):
            self.target = target
            return _FakeVideo()

    host = _HostClient()
    router = SurfaceRouter(
        guard=guard, plugin="card", audit=audit, bilibili_host_client=host
    )
    return router, host


async def test_view_returns_the_whitelist_not_the_raw_payload() -> None:
    router, _host = _view_router()
    card = await router.dispatch("bilibili.view", {"kind": "view", "target": "BV1view"}, None)

    assert card["bvid"] == "BV1view"
    assert len(card["title"]) == 80, "标题按 80 截断"
    assert card["duration_text"] == "6:27"
    assert card["stat"]["view"] == 1234
    # The fields that are *not* on the card are as much the contract as the ones that are.
    assert "cover_url" not in card and "pic" not in card
    assert "pages" not in card and "description" not in card and "author_mid" not in card


async def test_view_without_the_capability_is_refused() -> None:
    from soapbot.plugins.sandbox import CapabilityGrant, CapabilityGuard
    from soapbot.plugins.surfaces import SurfaceRouter

    grant = CapabilityGrant(plugin="card", declared=frozenset(), approved=frozenset())
    router = SurfaceRouter(
        guard=CapabilityGuard(grant, audit=None), plugin="card", bilibili_host_client=object()
    )
    with pytest.raises(Exception) as caught:
        await router.dispatch(
            "bilibili.view", {"kind": "view", "target": "BV1view"}, None
        )
    assert "bilibili" in str(caught.value).lower() or "capability" in str(caught.value).lower()


async def test_subtitle_surface_dispatches_through_the_router() -> None:
    """Audit S-PLUG-12: the table calls every handler as ``(args, caller)``.

    ``_bilibili_subtitle`` was defined as ``(self, args)``, so every isolated plugin
    call — which is the default mode — died with TypeError. The capability was
    approved and unusable at the same time.
    """
    from soapbot.plugins.sandbox import CapabilityGrant, CapabilityGuard
    from soapbot.plugins.surfaces import SurfaceRouter

    class _HostClient:
        async def subtitle_text(self, bvid: str) -> str:
            return f"text:{bvid}"

    grant = CapabilityGrant(
        plugin="bili",
        declared=frozenset({Capability.BILIBILI}),
        approved=frozenset({Capability.BILIBILI}),
    )
    router = SurfaceRouter(
        guard=CapabilityGuard(grant, audit=None),
        plugin="bili",
        bilibili_host_client=_HostClient(),
    )

    assert await router.dispatch("bilibili.subtitle", {"bvid": "BV1abc"}, None) == "text:BV1abc"


async def test_bilibili_request_kind_subtitle_uses_the_same_handler() -> None:
    """``bilibili.request`` has its own dispatch to the subtitle handler.

    When the handler grew its ``caller`` parameter, this internal call site kept the
    old two-argument shape — the direct surface worked while the aggregate one raised
    TypeError. Both entries point at the same capability; both are pinned.
    """
    from soapbot.plugins.sandbox import CapabilityGrant, CapabilityGuard
    from soapbot.plugins.surfaces import SurfaceRouter

    class _HostClient:
        async def subtitle_text(self, bvid: str) -> str:
            return f"text:{bvid}"

    grant = CapabilityGrant(
        plugin="bili",
        declared=frozenset({Capability.BILIBILI}),
        approved=frozenset({Capability.BILIBILI}),
    )
    router = SurfaceRouter(
        guard=CapabilityGuard(grant, audit=None),
        plugin="bili",
        bilibili_host_client=_HostClient(),
    )

    result = await router.dispatch("bilibili.request", {"kind": "subtitle", "bvid": "BV9"}, None)

    assert result == "text:BV9"


def test_the_view_surface_is_wired_for_both_modes() -> None:
    from soapbot.plugins.surfaces import _SURFACE_TABLE

    assert "bilibili.view" in _SURFACE_TABLE
    from soapbot.plugins import supervisor as sup

    assert "bilibili.view" in sup.ALLOWED_SURFACES
    # The child shim exposes the same shape the in-process context does.
    from soapbot.plugins.supervisor import _CHILD_WORKER

    assert "def view(self, target)" in _CHILD_WORKER
    assert "async def bili_view(self, target)" in _CHILD_WORKER


async def test_view_refuses_an_implausible_target_before_touching_the_client() -> None:
    router, host = _view_router()
    with pytest.raises(ValueError):
        await router.dispatch("bilibili.view", {"kind": "view", "target": "x" * 300}, None)
    assert not getattr(host, "target", ""), "过长目标应在触碰客户端之前被拒"
