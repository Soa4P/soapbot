"""Read-only UI Automation: enumerate windows and their control trees.

Why read-only, and why its own switch
-------------------------------------
The control plane (keyboard/mouse injection) exists and is off by default behind three
gates. This module adds the *observation* half that was the registered third increment:
the operator can ask "what is on this dedicated machine's screen, structurally" without
granting the bot the ability to click anything. Nothing here injects input.

Gates mirror the screen capability, because both observe the same dedicated machine:

1. ``SOAPBOT_UIA_ENABLED=true`` (its own flag — reading the tree is not implied by
   screen capture being on, and vice versa);
2. ``SOAPBOT_SCREEN_DEDICATED_MACHINE`` must equal this host's name (empty = refuse);
3. ``SOAPBOT_UIA_WINDOW_ALLOWLIST`` names the windows this may look at (comma-separated
   substrings; empty = refuse everything). Without it, reading a tree would enumerate
   whatever the person happens to have open.

Bounds are part of the contract, not tuning: depth 4, 200 nodes, 120 chars per name.
The output shapes are plain dicts so a CLI can print them and a test can compare them.

The backend is injectable. ``ComtypesBackend`` needs the optional ``soapbot[uia]`` extra;
tests use a fake tree, so the policy, the allowlist and the bounds are covered without
starting UI Automation (which needs an interactive desktop).
"""

from __future__ import annotations

import ctypes
import os
import re
import socket
from dataclasses import dataclass
from typing import Any, Protocol

MAX_DEPTH = 4
MAX_NODES = 200
NAME_LIMIT = 120

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_SPACES = re.compile(r"\s+")

#: ``PROCESS_QUERY_LIMITED_INFORMATION``: enough to read the image path of a process we
#: do not own, and the least privilege that answers "which executable is this window".
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def process_image_name(pid: int) -> str:
    """Basename of the executable behind ``pid``; empty when it cannot be read.

    The allowlist documents title *or executable name* matching, and titles change per
    document — without this the executable half of that promise would silently never
    match on the real backend. Windows-only; callers on other platforms never reach it.
    """
    if os.name != "nt" or not pid:
        return ""
    handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
        _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    if not handle:
        return ""
    try:
        size = ctypes.c_ulong(1024)
        buffer = ctypes.create_unicode_buffer(1024)
        ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(  # type: ignore[attr-defined]
            handle, 0, buffer, ctypes.byref(size)
        )
        if not ok:
            return ""
        return os.path.basename(buffer.value)
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]


class UiaRefusedError(RuntimeError):
    """The tree read was refused; ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class UiaUnavailableError(RuntimeError):
    """The platform half is missing (not Windows, or the optional extra is absent)."""


def clean_name(value: Any, *, limit: int = NAME_LIMIT) -> str:
    """One bounded, single-line name. Control characters are removed, not escaped: an
    escaped newline would still let a window title forge extra rows in the CLI output."""
    text = _CONTROL.sub(" ", str(value or ""))
    text = _SPACES.sub(" ", text).strip()
    return text[:limit]


@dataclass(frozen=True, slots=True)
class UiaPolicy:
    enabled: bool = False
    dedicated_machine: str = ""
    allowlist: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, settings: Any) -> UiaPolicy:
        raw = str(getattr(settings, "uia_window_allowlist", "") or "")
        entries = tuple(
            item.strip().casefold() for item in raw.split(",") if item.strip()
        )
        return cls(
            enabled=bool(getattr(settings, "uia_enabled", False)),
            dedicated_machine=str(
                getattr(settings, "screen_dedicated_machine", "") or ""
            ).strip(),
            allowlist=entries,
        )

    def check(self, *, hostname: str | None = None) -> None:
        """Raise unless this host may read the tree at all."""
        if not self.enabled:
            raise UiaRefusedError("uia_disabled")
        declared = self.dedicated_machine.casefold()
        if not declared:
            raise UiaRefusedError("uia_machine_undeclared")
        current = (hostname if hostname is not None else socket.gethostname()).casefold()
        if current != declared:
            raise UiaRefusedError("uia_machine_mismatch")

    def window_allowed(self, title: str, process_name: str = "") -> bool:
        """Allowlist is *substring* matching over title and executable name.

        Empty list = nothing allowed. Matching the executable means a window whose title
        changes per document can still be admitted without listing every title.
        """
        if not self.allowlist:
            return False
        haystack = f"{title}\n{process_name}".casefold()
        return any(entry in haystack for entry in self.allowlist)


class UiaBackend(Protocol):
    """The platform half. ``node`` is whatever the backend handed out."""

    def windows(self) -> list[dict[str, Any]]: ...

    def describe(self, node: Any) -> dict[str, Any]: ...

    def children(self, node: Any) -> list[Any]: ...


def list_windows(
    policy: UiaPolicy, backend: UiaBackend, *, hostname: str | None = None
) -> list[dict[str, Any]]:
    """Windows visible to this allowlist, with a stable index for ``read_tree``."""
    policy.check(hostname=hostname)
    out: list[dict[str, Any]] = []
    for window in backend.windows():
        title = clean_name(window.get("title"))
        process_name = clean_name(window.get("process_name"), limit=64)
        if not policy.window_allowed(title, process_name):
            continue
        out.append(
            {
                "index": len(out),
                "title": title,
                "process_name": process_name,
                "handle": int(window.get("handle") or 0),
                "title_hidden": not bool(title),
            }
        )
        if len(out) >= MAX_NODES:
            break
    return out


def bounded_describe(
    backend: UiaBackend, node: Any, *, depth: int
) -> dict[str, Any]:
    raw = backend.describe(node) or {}
    bounds = raw.get("bounds") or {}
    try:
        x, y = int(bounds.get("x") or 0), int(bounds.get("y") or 0)
        width, height = int(bounds.get("w") or 0), int(bounds.get("h") or 0)
    except (TypeError, ValueError):
        x = y = width = height = 0
    return {
        "depth": depth,
        "role": clean_name(raw.get("role"), limit=48),
        "name": clean_name(raw.get("name")),
        "automation_id": clean_name(raw.get("automation_id"), limit=64),
        "x": x,
        "y": y,
        "w": max(0, width),
        "h": max(0, height),
    }


def read_tree(
    policy: UiaPolicy,
    backend: UiaBackend,
    *,
    index: int = 0,
    depth: int = MAX_DEPTH,
    max_nodes: int = MAX_NODES,
    hostname: str | None = None,
) -> dict[str, Any]:
    """Depth- and node-bounded tree for one allowlisted window.

    ``index`` refers to the *filtered* list from :func:`list_windows`, not to a raw
    window handle: an unchecked handle would let a caller name a window the allowlist
    excluded.
    """
    windows = list_windows(policy, backend, hostname=hostname)
    if index < 0 or index >= len(windows):
        raise UiaRefusedError("uia_window_not_listed")
    window = windows[index]
    depth = max(1, min(int(depth), MAX_DEPTH))
    max_nodes = max(1, min(int(max_nodes), MAX_NODES))

    roots = [node for node in backend.children(None) if backend.describe(node)]
    if not roots:  # pragma: no cover - every real backend has at least one window
        raise UiaUnavailableError("uia tree is empty")

    # Find the window node by handle among the top-level nodes. Falling back to the
    # first node would read a window the allowlist did not select.
    target = int(window["handle"])
    root = None
    for node in roots:
        described = backend.describe(node) or {}
        if target and int(described.get("handle") or 0) == target:
            root = node
            break
    if root is None:
        raise UiaRefusedError("uia_window_not_found")

    nodes: list[dict[str, Any]] = []
    stack: list[tuple[Any, int]] = [(root, 0)]
    truncated = False
    while stack and len(nodes) < max_nodes:
        node, level = stack.pop()
        nodes.append(bounded_describe(backend, node, depth=level))
        if level + 1 >= depth:
            continue
        children = backend.children(node)
        remaining = max_nodes - len(nodes)
        if len(children) > remaining:
            truncated = True
        # LIFO + reversed(): the first child is read first, so a tight cap truncates the
        # tail of the tree rather than the beginning.
        stack.extend((child, level + 1) for child in reversed(children[: max(0, remaining)]))
    truncated = truncated or bool(stack)
    return {
        "window": window,
        "depth": depth,
        "max_nodes": max_nodes,
        "truncated": truncated,
        "nodes": nodes,
    }


class ComtypesBackend:
    """Real UI Automation through ``comtypes`` (optional ``soapbot[uia]`` extra).

    Not exercised by the test suite: UIA needs an interactive desktop, and the tests
    must not read the operator's real windows. The bounds and gates above are covered
    with a fake backend; this class is the thin adapter.
    """

    def __init__(self) -> None:
        if os.name != "nt":
            raise UiaUnavailableError("uia_is_windows_only")
        try:
            import comtypes
            import comtypes.client
            from comtypes.gen import UIAutomationClient
        except ImportError as exc:  # pragma: no cover - platform/extra dependent
            raise UiaUnavailableError(
                "comtypes is not installed; install the extra: pip install 'soapbot[uia]'"
            ) from exc
        comtypes.CoInitialize()
        self._uia = comtypes.client.CreateObject(
            UIAutomationClient.CUIAutomation,
            interface=UIAutomationClient.IUIAutomation,
        )
        self._walker = self._uia.RawViewWalker

    def windows(self) -> list[dict[str, Any]]:  # pragma: no cover - needs a desktop
        out: list[dict[str, Any]] = []
        node = self._walker.GetFirstChild(self._uia.GetRootElement())
        while node is not None:
            described = self.describe(node)
            out.append(
                {
                    "title": described.get("name", ""),
                    "process_name": described.get("process_name", ""),
                    "handle": described.get("handle", 0),
                }
            )
            node = self._walker.GetNextSibling(node)
        return out

    def describe(self, node: Any) -> dict[str, Any]:  # pragma: no cover - needs a desktop
        if node is None:
            return {}
        try:
            rectangle = node.CurrentBoundingRectangle
            return {
                "role": node.CurrentLocalizedControlType,
                "name": node.CurrentName,
                "automation_id": node.CurrentAutomationId,
                "handle": int(node.CurrentNativeWindowHandle or 0),
                "process_name": process_image_name(int(node.CurrentProcessId or 0)),
                "bounds": {
                    "x": int(rectangle.left),
                    "y": int(rectangle.top),
                    "w": int(rectangle.right - rectangle.left),
                    "h": int(rectangle.bottom - rectangle.top),
                },
            }
        except Exception:
            # A window can vanish between two calls; that node contributes no row.
            return {}

    def children(self, node: Any) -> list[Any]:  # pragma: no cover - needs a desktop
        if node is None:
            root = self._uia.GetRootElement()
            first = self._walker.GetFirstChild(root)
        else:
            first = self._walker.GetFirstChild(node)
        out: list[Any] = []
        current = first
        limit = MAX_NODES * 4
        while current is not None and len(out) < limit:
            out.append(current)
            current = self._walker.GetNextSibling(current)
        return out
