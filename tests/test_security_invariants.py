"""Security invariants that must fail in CI, not just be promised in prose.

Two premises the approval model depends on:

1. Every host surface is denied when the plugin holds no grants. A surface that does
   work before asking the guard is an unapproved capability, whatever the manifest
   says. ``log.write`` is deliberately exempt (it is observable and rate-limited, not
   privileged) and is asserted separately.
2. ``digest_tree`` covers the *manifest* too, so changing a capability declaration
   changes the approved bytes. If it only hashed ``.py`` files, an operator could
   approve `command` and the same digest would still verify after the manifest asked
   for `http`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from soapbot.plugins.integrity import digest_tree
from soapbot.plugins.sandbox import (
    CapabilityDeniedError,
    CapabilityGrant,
    CapabilityGuard,
)
from soapbot.plugins.surfaces import _SURFACE_TABLE, SurfaceRouter

#: Minimal arguments that pass each handler's own shape checks, so the *guard* is
#: what decides. Surfaces that validate arguments first would otherwise raise
#: ValueError and hide a missing guard behind a validation error.
_ARGS: dict[str, dict] = {
    "bilibili.subtitle": {"kind": "subtitle", "bvid": "BV1xx411c7mD"},
    "bilibili.view": {"kind": "view", "target": "BV1xx411c7mD"},
}

_EXEMPT = {"log.write"}


def _router_with_no_grants() -> SurfaceRouter:
    guard = CapabilityGuard(
        CapabilityGrant(plugin="p", declared=frozenset(), approved=frozenset()),
        audit=None,
    )
    return SurfaceRouter(guard=guard, plugin="p")


@pytest.mark.parametrize("surface", sorted(set(_SURFACE_TABLE) - _EXEMPT))
async def test_no_surface_works_without_a_grant(surface: str) -> None:
    router = _router_with_no_grants()
    caller = SimpleNamespace(session_key="qq:group:1", user_id="1", role="member")
    with pytest.raises(CapabilityDeniedError):
        await router.dispatch(surface, _ARGS.get(surface, {}), caller)


async def test_log_write_is_observable_and_rate_limited_not_capability_gated() -> None:
    router = _router_with_no_grants()
    caller = SimpleNamespace(session_key="qq:group:1", user_id="1", role="member")
    # No CapabilityDeniedError: an ungated log line is intentional (it is audited and
    # quota-limited). The assertion pins that this is the *only* ungated surface.
    result = await router.dispatch("log.write", {"message": "hello"}, caller)
    assert isinstance(result, bool)


def test_digest_changes_when_the_capability_declaration_changes(tmp_path) -> None:
    plugin = tmp_path / "demo"
    plugin.mkdir()
    (plugin / "main.py").write_text("class Plugin: pass\n", encoding="utf-8")
    manifest = plugin / "plugin.yaml"
    manifest.write_text(
        "name: demo\nversion: 1.0.0\nentry: main:Plugin\n"
        "description: d\ncapabilities:\n  - command\n",
        encoding="utf-8",
    )
    approved = digest_tree(plugin)

    manifest.write_text(
        "name: demo\nversion: 1.0.0\nentry: main:Plugin\n"
        "description: d\ncapabilities:\n  - command\n  - http\n",
        encoding="utf-8",
    )

    assert digest_tree(plugin) != approved, (
        "the approved digest must change when capabilities change; otherwise an "
        "operator approves one capability set and the same digest verifies a wider one"
    )
