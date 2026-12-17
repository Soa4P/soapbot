"""Every API route authenticates, unless it is on the public list with a reason.

The failure this closes is not "somebody forgot a decorator" — it is that nothing
noticed. FastAPI's `include_router` does not require a `dependencies=` argument, so a
new router (or a new file with its own `APIRouter()`) is public until someone adds
auth to each handler. That is the shape of CVE-2026-50027, where an entire router ran
without authentication because the file never imported `Depends`.

The check walks the dependency tree FastAPI itself builds for the route, so it sees
router-level dependencies and per-handler ones alike — the two styles this codebase
mixes deliberately (`admin.py` declares a floor once; most modules declare per route).

`_IncludedRouter` is FastAPI's wrapper around an included router: it holds the router
in `original_router` and its own `.routes` is empty, so a plain walk of `app.routes`
would report five routes and call it a day. Flattening is what makes this a gate
rather than decoration.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.routing import APIRoute

from soapbot.api import auth as auth_module
from soapbot.app import create_app

ROOT = Path(__file__).resolve().parents[1]

#: Routes that are deliberately reachable without a credential, each with the reason a
#: reader needs to judge whether it should still be there. Adding an entry is the point
#: where "public" becomes a decision instead of an omission.
PUBLIC: dict[tuple[str, str], str] = {
    ("POST", "/api/auth/login"): "bootstrap token in the body; there is no session yet",
    ("GET", "/api/auth/status"): "the login page asks whether a session exists",
    ("POST", "/api/accounts/login"): "username + password in the body; no session yet",
    ("POST", "/api/accounts/register"): "invite code in the body; creates the account",
    ("GET", "/api/chat/surfaces"): "which clients are on, so the login page can hide tabs",
    ("GET", "/api/health"): "liveness for the desktop shell",
    ("GET", "/healthz"): "container health probe",
    ("GET", "/readyz"): "readiness probe; reports degraded flags, not data",
    ("GET", "/{full_path:path}"): "the SPA bundle itself; every API call it makes is gated",
}

#: Routes this gate must see. A scan that finds nothing passes for the wrong reason.
MINIMUM_ROUTES = 100


def _walk(routes):
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _walk(inner.routes)
        elif isinstance(route, APIRoute):
            yield route


def _dependency_calls(dependant) -> list:
    """Every dependency callable in the tree, including nested ones."""
    found: list = []
    stack = [dependant]
    while stack:
        node = stack.pop()
        call = getattr(node, "call", None)
        if call is not None:
            found.append(call)
        stack.extend(getattr(node, "dependencies", []) or [])
    return found


def _authenticates(route: APIRoute) -> bool:
    for call in _dependency_calls(route.dependant):
        if getattr(call, "__module__", "") != auth_module.__name__:
            continue
        qualname = getattr(call, "__qualname__", "")
        # ``require_role``/``require_permission`` return closures, so the qualname is
        # "require_role.<locals>.dependency" — matching on the name covers both the
        # factories and the plain ``require_api_auth`` coroutine.
        if "require_" in qualname or "authenticate" in qualname:
            return True
    return False


def _route_keys() -> list[tuple[str, str]]:
    app = create_app()
    keys: list[tuple[str, str]] = []
    for route in _walk(app.routes):
        for method in sorted(m for m in route.methods if m not in {"HEAD", "OPTIONS"}):
            keys.append((method, route.path))
    return keys


def test_the_scan_sees_the_whole_api() -> None:
    keys = _route_keys()

    assert len(keys) >= MINIMUM_ROUTES, (
        f"only {len(keys)} routes were found; the router flattening is broken "
        "(FastAPI wraps included routers in _IncludedRouter)"
    )


def test_every_route_outside_the_public_list_authenticates() -> None:
    app = create_app()
    unguarded: list[str] = []
    for route in _walk(app.routes):
        for method in sorted(m for m in route.methods if m not in {"HEAD", "OPTIONS"}):
            if (method, route.path) in PUBLIC:
                continue
            if not _authenticates(route):
                unguarded.append(f"{method} {route.path}")

    assert not unguarded, (
        "these routes have no authentication dependency: "
        f"{sorted(unguarded)}. Add Depends(require_api_auth) (or a role/permission "
        "dependency), or add the route to PUBLIC with the reason it is safe."
    )


def test_the_public_list_has_no_stale_entries() -> None:
    """An exemption for a route that no longer exists hides the next real one."""
    existing = set(_route_keys())

    stale = sorted(key for key in PUBLIC if key not in existing)

    assert not stale, f"PUBLIC names routes that do not exist: {stale}"


def test_no_security_code_reads_the_host_rebuilt_url() -> None:
    """Auth/logging must use the raw ASGI scope path, not a URL rebuilt from Host.

    ``request.url.path``/``hostname`` follow the unvalidated Host header (BadHost,
    CVE-2026-48710); the router matches on ``scope["path"]``. Even for log fields the
    two can disagree, so the codebase keeps zero reads of the rebuilt components.
    """
    needles = ("request.url.path", "request.url.hostname", "request.url.host")
    hits: list[str] = []
    for path in (ROOT / "src" / "soapbot").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in needles:
            if needle in text:
                hits.append(f"{path.relative_to(ROOT).as_posix()}: {needle}")
    assert not hits, f"rebuilt request.url components used in security paths: {sorted(hits)}"


def test_the_detector_separates_guarded_from_unguarded_routes() -> None:
    """Reverse case: the gate must not pass because it recognises every route."""
    from fastapi import APIRouter, Depends
    from fastapi.routing import APIRoute as _APIRoute

    from soapbot.api.auth import require_api_auth

    plain = APIRouter()

    @plain.get("/open")
    async def _open() -> dict[str, bool]:
        return {}

    guarded = APIRouter()

    @guarded.get("/closed")
    async def _closed(_: dict = Depends(require_api_auth)) -> dict[str, bool]:
        return {}

    open_route = next(r for r in plain.routes if isinstance(r, _APIRoute))
    closed_route = next(r for r in guarded.routes if isinstance(r, _APIRoute))

    assert _authenticates(open_route) is False
    assert _authenticates(closed_route) is True
