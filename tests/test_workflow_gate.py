"""The workflow gate has to catch a tag pin, and must not fail on local actions.

Each case is written as a workflow snippet rather than a temp file: the parser only
needs text, and a snippet makes the failure mode under test readable next to the
assertion.
"""

from __future__ import annotations

from scripts.check_workflows import check, scan_workflow

PINNED = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"


def _workflow(*uses: str, permissions: str = "permissions:\n  contents: read\n") -> str:
    lines = ["name: test", "on: push", permissions, "jobs:", "  build:", "    steps:"]
    lines += [f"      - uses: {target}" for target in uses]
    return "\n".join(lines) + "\n"


def test_the_repository_workflows_pass() -> None:
    assert check() == []


def test_pull_request_target_is_rejected() -> None:
    """The trigger runs with the base repo's secrets; installing PR code there leaks them."""
    text = "name: t\non:\n  pull_request_target:\n    types: [opened]\n" + _workflow(PINNED)[
        len("name: test\non: push\n") :
    ]

    codes = [f.code for f in scan_workflow(text, "t.yml")]

    assert "workflow.pull_request_target" in codes


def test_checking_out_the_pr_head_is_rejected() -> None:
    """A `pull_request` job that checks out `head.sha` is running the PR's code."""
    text = _workflow(PINNED) + "      - uses: actions/checkout@x\n        with:\n" + (
        "          ref: ${{ github.event.pull_request.head.sha }}\n"
    )

    codes = [f.code for f in scan_workflow(text, "t.yml")]

    assert "workflow.pr_head_ref" in codes


def test_comparing_the_fork_name_is_not_a_head_checkout() -> None:
    """`head.repo.full_name` is how a workflow refuses fork PRs — it must not be flagged."""
    text = _workflow(PINNED) + (
        "      - name: skip forks\n"
        "        if: github.event.pull_request.head.repo.full_name != github.repository\n"
        '        run: echo "fork"\n'
    )

    assert scan_workflow(text, "t.yml") == []


def test_a_tag_pin_is_rejected() -> None:
    findings = scan_workflow(_workflow("actions/checkout@v7"), "ci.yml")

    assert [f.code for f in findings] == ["workflow.sha_pin"]
    assert "actions/checkout@v7" in findings[0].detail


def test_a_branch_pin_is_rejected() -> None:
    findings = scan_workflow(_workflow("dtolnay/rust-toolchain@stable"), "ci.yml")

    assert [f.code for f in findings] == ["workflow.sha_pin"]


def test_a_short_sha_is_rejected() -> None:
    findings = scan_workflow(_workflow("actions/checkout@3d3c42e"), "ci.yml")

    assert [f.code for f in findings] == ["workflow.sha_pin"]


def test_a_local_action_needs_no_sha() -> None:
    """`./.github/actions/x` is this repository at this commit; a SHA would be circular."""
    assert scan_workflow(_workflow("./.github/actions/pack"), "ci.yml") == []


def test_a_docker_action_needs_a_digest() -> None:
    assert [f.code for f in scan_workflow(_workflow("docker://alpine:3"), "ci.yml")] == [
        "workflow.docker_digest"
    ]
    pinned = "docker://alpine@sha256:" + "a" * 64
    assert scan_workflow(_workflow(pinned), "ci.yml") == []


def test_missing_top_level_permissions_is_rejected() -> None:
    text = _workflow(PINNED, permissions="").replace("permissions:\n  contents: read\n", "")

    findings = scan_workflow(text, "ci.yml")

    assert [f.code for f in findings] == ["workflow.permissions"]


def test_a_pinned_workflow_with_permissions_passes() -> None:
    assert scan_workflow(_workflow(PINNED), "ci.yml") == []
