"""Read-only UIA tree: gates, allowlist, bounds and sanitisation.

The real backend needs an interactive desktop, so the tests inject a fake tree. What is
covered here is everything that would let an operator read something they did not name:

* the three gates (flag, declared machine, hostname match) each refuse on their own;
* the allowlist is closed by default, matches case-insensitively on title *or* process
  name, and ``read_tree`` can only address windows that survived the filter;
* depth and node caps truncate instead of growing;
* names are single-line and bounded — a window title must not be able to forge rows in
  the CLI output.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import pytest

from soapbot.uia.tree import (
    MAX_DEPTH,
    MAX_NODES,
    UiaPolicy,
    UiaRefusedError,
    clean_name,
    list_windows,
    read_tree,
)


@dataclass
class _Node:
    role: str = "pane"
    name: str = ""
    automation_id: str = ""
    handle: int = 0
    bounds: tuple[int, int, int, int] = (0, 0, 100, 40)
    kids: list[_Node] = field(default_factory=list)


class _FakeBackend:
    def __init__(self, roots: list[_Node]) -> None:
        self._roots = roots

    def windows(self) -> list[dict]:
        return [
            {"title": node.name, "process_name": "", "handle": node.handle}
            for node in self._roots
        ]

    def describe(self, node):
        if node is None:
            return {}
        x, y, w, h = node.bounds
        return {
            "role": node.role,
            "name": node.name,
            "automation_id": node.automation_id,
            "handle": node.handle,
            "bounds": {"x": x, "y": y, "w": w, "h": h},
        }

    def children(self, node):
        return list(self._roots) if node is None else list(node.kids)


def _policy(**overrides) -> UiaPolicy:
    values = {
        "enabled": True,
        "dedicated_machine": "bot-machine",
        "allowlist": ("notes",),
    }
    values.update(overrides)
    return UiaPolicy(**values)


def _tree() -> _FakeBackend:
    child = _Node(role="edit", name="text child", automation_id="edit1")
    deep = _Node(role="text", name="deep", kids=[_Node(role="text", name="deeper")])
    other = _Node(role="button", name="OK")
    root = _Node(name="Notes - 笔记本", handle=55, kids=[child, deep, other])
    hidden = _Node(name="Private browser", handle=66)
    return _FakeBackend([root, hidden])


def test_each_gate_refuses_on_its_own() -> None:
    with pytest.raises(UiaRefusedError) as disabled:
        _policy(enabled=False).check(hostname="bot-machine")
    assert disabled.value.code == "uia_disabled"

    with pytest.raises(UiaRefusedError) as undeclared:
        _policy(dedicated_machine="").check(hostname="bot-machine")
    assert undeclared.value.code == "uia_machine_undeclared"

    with pytest.raises(UiaRefusedError) as mismatch:
        _policy().check(hostname="someone-laptop")
    assert mismatch.value.code == "uia_machine_mismatch"


def test_an_empty_allowlist_allows_nothing() -> None:
    assert _policy(allowlist=()).window_allowed("Notes - 笔记本") is False
    assert _policy(allowlist=()).window_allowed("", "") is False


def test_the_allowlist_matches_title_or_process_case_insensitively() -> None:
    policy = _policy(allowlist=("notes", "notepad.exe"))

    assert policy.window_allowed("NOTES - whatever")
    assert policy.window_allowed("Untitled", "C:/Windows/Notepad.exe")
    assert not policy.window_allowed("Private browser", "chrome.exe")


def test_listing_returns_only_allowlisted_windows_with_a_stable_index() -> None:
    windows = list_windows(_policy(), _tree(), hostname="bot-machine")

    assert [w["title"] for w in windows] == ["Notes - 笔记本"]
    assert windows[0]["index"] == 0
    assert windows[0]["handle"] == 55


def test_read_tree_cannot_address_a_window_the_allowlist_excluded() -> None:
    with pytest.raises(UiaRefusedError) as exc:
        read_tree(_policy(), _tree(), index=1, hostname="bot-machine")
    assert exc.value.code == "uia_window_not_listed"


def test_the_tree_is_depth_bounded() -> None:
    result = read_tree(_policy(), _tree(), depth=2, hostname="bot-machine")

    assert result["depth"] == 2
    assert all(node["depth"] < 2 for node in result["nodes"])
    assert not any(node["name"] == "deeper" for node in result["nodes"])


def test_the_tree_is_node_bounded_and_reports_truncation() -> None:
    result = read_tree(_policy(), _tree(), max_nodes=2, hostname="bot-machine")

    assert len(result["nodes"]) == 2
    assert result["truncated"] is True


def test_depth_and_nodes_are_clamped_to_the_documented_maxima() -> None:
    result = read_tree(
        _policy(), _tree(), depth=99, max_nodes=10_000, hostname="bot-machine"
    )

    assert result["depth"] == MAX_DEPTH
    assert result["max_nodes"] == MAX_NODES


def test_names_are_single_line_and_bounded() -> None:
    assert clean_name("a\nb\tc") == "a b c"
    assert "\n" not in clean_name("line1\r\nline2")
    assert len(clean_name("x" * 500)) == 120
    assert clean_name(None) == ""


def test_a_name_that_tries_to_forge_rows_is_flattened() -> None:
    node = _Node(role="text", name="first\n0  SOAPBOT  admin")
    backend = _FakeBackend([_Node(name="Notes", handle=1, kids=[node])])

    result = read_tree(_policy(), backend, hostname="bot-machine")

    names = [entry["name"] for entry in result["nodes"]]
    assert all("\n" not in name for name in names)


def test_a_window_handle_that_disappeared_is_refused_not_substituted() -> None:
    class _Inconsistent(_FakeBackend):
        """Lists one window but the tree no longer contains it (closed between calls)."""

        def windows(self):
            return [{"title": "Notes", "process_name": "", "handle": 55}]

        def children(self, node):
            if node is None:
                return [_Node(name="Notes", handle=56)]
            return []

    with pytest.raises(UiaRefusedError) as exc:
        read_tree(_policy(), _Inconsistent([]), hostname="bot-machine")
    assert exc.value.code == "uia_window_not_found"


def test_the_cli_refuses_before_touching_ui_automation(monkeypatch, capsys) -> None:
    """The default settings have the flag off, so the command must refuse without COM."""
    from soapbot import cli
    from soapbot.uia import tree as tree_mod

    class _Backend:
        def windows(self):
            raise AssertionError("the backend must not be consulted when the gate refuses")

    monkeypatch.setattr(tree_mod, "ComtypesBackend", lambda: _Backend())

    assert cli.main(["uia", "list"]) == 1
    output = capsys.readouterr().out
    assert "拒绝读取" in output and "uia_disabled" in output


def test_process_image_name_answers_for_the_current_process() -> None:
    """The allowlist promises executable matching; the real backend must deliver it.

    Without this resolution the executable half of ``UIA_WINDOW_ALLOWLIST`` matched
    nothing on Windows — the docs said it worked, the backend returned "".
    """
    from soapbot.uia.tree import process_image_name

    if os.name != "nt":
        pytest.skip("process image names are Windows-only")

    name = process_image_name(os.getpid())
    assert name.lower().endswith(".exe"), name
    assert process_image_name(0) == ""
