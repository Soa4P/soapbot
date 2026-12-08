"""The community index is a discovery source, never a trust source.

Every test here is about a boundary that would be easy to erode later: the index must not
be able to install anything, must not be able to *unblock* a version this repository
blocked, must not take the plugin page down when it fails, and must not hand a deeply
nested document to a recursive parser.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from soapbot.plugins.index_client import (
    MAX_INDEX_BYTES,
    IndexClient,
    IndexSnapshot,
    load_local_blocklist,
)
from soapbot.plugins.installer import InstallError, install_from_zip
from soapbot.plugins.manifest import (
    Channel,
    ManifestError,
    block_key,
    parse_manifest,
    version_key,
)


def _transport(payload: bytes | None, *, status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if payload is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(status, content=payload)

    return httpx.MockTransport(handler)


def _client(payload: bytes | None, *, status: int = 200, blocked: dict | None = None) -> IndexClient:
    return IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        ttl=900.0,
        transport=_transport(payload, status=status),
    )


def _index(**overrides) -> bytes:
    body = {
        "plugins": [
            {
                "name": "weather",
                "versions": ["1.0.0", "1.1.0"],
                "summary": "天气查询",
                "author": "someone",
                "repository": "https://example.invalid/weather",
            }
        ],
        "blocked_versions": [{"name": "weather", "version": "1.0.0", "reason": "凭据泄露"}],
    }
    body.update(overrides)
    return json.dumps(body).encode()


@pytest.mark.asyncio
async def test_parses_entries_and_blocks() -> None:
    snapshot = await _client(_index()).snapshot()

    assert snapshot.available
    assert [e.name for e in snapshot.entries] == ["weather"]
    assert snapshot.entries[0].versions == ("1.0.0", "1.1.0")
    assert snapshot.entries[0].latest == "1.1.0"
    assert snapshot.blocked_reason("weather", "1.0.0") == "凭据泄露"
    assert snapshot.blocked_reason("weather", "1.1.0") == ""


@pytest.mark.asyncio
async def test_unreachable_index_degrades_instead_of_raising() -> None:
    """A plugin page that 500s when GitHub is slow is worse than one without a catalogue."""
    snapshot = await _client(None).snapshot()

    assert not snapshot.available
    assert snapshot.entries == ()
    assert snapshot.error


@pytest.mark.asyncio
async def test_non_200_is_reported_with_the_status() -> None:
    snapshot = await _client(b"{}", status=503).snapshot()

    assert not snapshot.available
    assert "503" in snapshot.error


@pytest.mark.asyncio
async def test_malformed_json_is_rejected() -> None:
    snapshot = await _client(b"{not json").snapshot()

    assert not snapshot.available
    assert "JSON" in snapshot.error


@pytest.mark.asyncio
async def test_deeply_nested_document_is_refused_before_parsing() -> None:
    """`json.loads` recurses; RecursionError is not a JSONDecodeError."""
    deep = b'{"plugins":' + b"[" * 5000 + b"]" * 5000 + b"}"

    snapshot = await _client(deep).snapshot()

    assert not snapshot.available
    assert "嵌套" in snapshot.error


@pytest.mark.asyncio
async def test_oversized_index_is_refused() -> None:
    snapshot = await _client(b"x" * (MAX_INDEX_BYTES + 1)).snapshot()

    assert not snapshot.available
    assert "体积" in snapshot.error


@pytest.mark.asyncio
async def test_the_size_cap_is_applied_while_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit S-SUP-11: the cap must bound memory, not just reject afterwards.

    The old code called ``client.get`` and compared ``len(response.content)`` — the
    whole body was already allocated by then. The cap now lives in the read loop
    (``read_capped``); shrinking the module constant to a few bytes proves that is
    the value the reader enforces rather than a number checked after the fact.
    """
    import soapbot.plugins.index_client as module

    monkeypatch.setattr(module, "MAX_INDEX_BYTES", 64)

    snapshot = await _client(_index()).snapshot()

    assert not snapshot.available
    assert "体积" in snapshot.error


@pytest.mark.asyncio
async def test_malformed_entries_are_skipped_not_fatal() -> None:
    payload = json.dumps(
        {
            "plugins": [
                {"name": ""},
                {"summary": "no name"},
                "not a dict",
                {"name": "good", "versions": ["2.0.0", ""]},
            ]
        }
    ).encode()

    snapshot = await _client(payload).snapshot()

    assert snapshot.available
    assert [e.name for e in snapshot.entries] == ["good"]
    assert snapshot.entries[0].versions == ("2.0.0",)


@pytest.mark.asyncio
async def test_control_characters_are_stripped_from_display_fields() -> None:
    payload = json.dumps(
        {"plugins": [{"name": "x", "summary": "line\nbreak\x00null"}]}
    ).encode()

    snapshot = await _client(payload).snapshot()

    assert snapshot.entries[0].summary == "linebreaknull"


@pytest.mark.asyncio
async def test_cache_is_reused_within_ttl() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=_index())

    client = IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        ttl=900.0,
        transport=httpx.MockTransport(handler),
    )

    await client.snapshot()
    await client.snapshot()

    # Four files per fetch now: plugins.json, plugin_versions.json (the digest anchor for
    # one-click install), archived_plugins.json (S-SUP-08) and index.sig.json (S-SUP-01).
    # Cache reuse means the *set* is fetched once.
    assert calls == 4


@pytest.mark.asyncio
async def test_force_bypasses_the_cache() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=_index())

    client = IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        ttl=900.0,
        transport=httpx.MockTransport(handler),
    )

    await client.snapshot()
    await client.snapshot(force=True)

    assert calls == 8  # two fetches × (catalogue + versions + archived + signature)


@pytest.mark.asyncio
async def test_no_configured_index_is_not_an_error() -> None:
    """The default deployment has no index; the panel must say so, not "failed"."""
    snapshot = await IndexClient("").snapshot()

    assert not snapshot.available
    assert snapshot.error == ""


@pytest.mark.asyncio
async def test_remote_index_cannot_lift_a_local_block(tmp_path: Path) -> None:
    """The whole point of two lists: a remote file may add a block, never remove one."""
    local = tmp_path / "blocked.json"
    local.write_text(
        json.dumps(
            {"blocked": [{"name": "weather", "version": "1.1.0", "reason": "本地决定"}]}
        ),
        encoding="utf-8",
    )
    payload = json.dumps(
        {
            "plugins": [],
            # The remote list simply does not mention 1.1.0. If merging were a replace,
            # the local block would vanish and the version would become installable.
            "blocked_versions": [{"name": "other", "version": "9.9.9", "reason": "远程"}],
        }
    ).encode()

    client = IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        blocklist_path=local,
        transport=_transport(payload),
    )
    snapshot = await client.snapshot()

    assert snapshot.blocked_reason("weather", "1.1.0") == "本地决定"
    assert snapshot.blocked_reason("other", "9.9.9") == "远程"


def test_missing_local_blocklist_warns_but_does_not_raise(tmp_path: Path) -> None:
    """A wheel that lost the file must still start; it is logged because silence is the
    failure mode that looks identical to "nothing is blocked"."""
    assert load_local_blocklist(tmp_path / "absent.json") == {}


def test_shipped_blocklist_is_readable() -> None:
    """The file that ships with the package must parse. An empty list is fine."""
    assert isinstance(load_local_blocklist(), dict)


def test_shipped_blocklist_is_not_empty() -> None:
    """S-SUP-18: the "works offline and cannot be emptied" claim needs entries.

    For a while the shipped file parsed fine and blocked nothing — the offline floor
    existed as a schema, not as content, and every block depended on the remote index
    the floor was supposed to outlive. This pins the shipped list to the reviewed
    decisions: if a future cleanup empties it, the test forces that to be a deliberate
    act (with a new reason recorded here), not a silent regression.
    """
    shipped = load_local_blocklist()

    assert shipped, "随包封禁表不得回退为空——离线防线需要内容而不是结构"
    # Every entry carries a human-readable reason: a block nobody can explain is a
    # block nobody can review.
    for key, reason in shipped.items():
        assert reason.strip(), f"条目 {key} 缺少封禁理由"


@pytest.mark.asyncio
async def test_a_shipped_block_survives_a_remote_that_sends_nothing(tmp_path: Path) -> None:
    """The offline floor does its job exactly when the network gives no answer."""
    payload = json.dumps({"plugins": [], "blocked_versions": []}).encode()
    client = IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        transport=_transport(payload),
    )
    snapshot = await client.snapshot()

    shipped = load_local_blocklist()
    some_key = next(iter(shipped))
    name, _, version = some_key.rpartition("@")
    assert snapshot.blocked_reason(name, version) == shipped[some_key]


# ---------------------------------------------------------------- manifest channel


def _manifest(**overrides) -> dict:
    body = {
        "name": "demo",
        "version": "1.0.0",
        "entry": "main:Demo",
        "capabilities": ["command"],
    }
    body.update(overrides)
    return body


def test_channel_defaults_to_community() -> None:
    """Absent means community: the weaker claim, so a forgotten field cannot look official."""
    manifest = parse_manifest(_manifest())

    assert manifest.channel is Channel.COMMUNITY
    assert manifest.to_dict()["channel"] == "community"


def test_official_channel_round_trips() -> None:
    manifest = parse_manifest(_manifest(channel="official"))

    assert manifest.channel is Channel.OFFICIAL
    assert manifest.to_dict()["channel"] == "official"


def test_unknown_channel_is_rejected() -> None:
    """A typo like `offical` must not silently land in the community bucket."""
    with pytest.raises(ManifestError, match="unknown channel"):
        parse_manifest(_manifest(channel="offical"))


# ---------------------------------------------------------------- install refusal


def _zip(files: dict[str, str]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def _package(version: str) -> bytes:
    # Quoted on purpose: YAML reads an unquoted `1.0` as a float, which the manifest
    # parser rejects as "not a string" before any blocklist is consulted. That would
    # make the short-spelling test pass for the wrong reason, so the version is always
    # written as a string here — the same thing a JSON manifest would produce.
    manifest = (
        "name: demo\n"
        f'version: "{version}"\n'
        "entry: main:Demo\n"
        "capabilities:\n"
        "  - command\n"
    )
    return _zip({"plugin.yaml": manifest, "main.py": "class Demo:\n    pass\n"})


def test_blocked_version_is_refused_before_commit(tmp_path: Path) -> None:
    """A blocked version must not replace a working install."""
    existing = tmp_path / "demo"
    existing.mkdir()
    (existing / "plugin.yaml").write_text("name: demo\nversion: 0.9.0\n", encoding="utf-8")

    with pytest.raises(InstallError, match="封禁"):
        install_from_zip(_package("1.0.0"), tmp_path, blocked={"demo@1.0.0": "凭据泄露"})

    # The old version is still there, untouched.
    assert "0.9.0" in (existing / "plugin.yaml").read_text(encoding="utf-8")


def test_unblocked_version_installs(tmp_path: Path) -> None:
    result = install_from_zip(_package("1.0.0"), tmp_path, blocked={"demo@2.0.0": "other"})

    assert result.name == "demo"
    assert (tmp_path / "demo" / "plugin.yaml").is_file()


def test_blocked_version_cannot_be_bypassed_with_short_spelling(tmp_path: Path) -> None:
    """`1.0` and `1.0.0` are the same release, so a block must cover both.

    The manifest grammar accepts either spelling, and the blocklist is keyed by string.
    A literal lookup therefore made the block advisory: publish `evil@1.0.0`, get it
    blocked, then ship a manifest that says `1.0` and install the identical bytes while
    the check appears to have run. Normalising both sides closes that.
    """
    with pytest.raises(InstallError, match="封禁"):
        install_from_zip(_package("1.0"), tmp_path, blocked={"demo@1.0.0": "凭据泄露"})

    assert not (tmp_path / "demo").exists()


def test_blocked_reason_matches_the_key_the_installer_uses() -> None:
    """The panel's answer and the installer's refusal must agree.

    If they disagree the UI says a version is fine and the upload then fails with no
    visible cause, which reads as a broken button rather than a policy.
    """
    snapshot = IndexSnapshot(available=True, blocked={"demo@1.0.0": "凭据泄露"})

    assert snapshot.blocked_reason("demo", "1.0") == "凭据泄露"
    assert snapshot.blocked_reason("demo", "1.0.0") == "凭据泄露"
    assert snapshot.blocked_reason("demo", "1.0.1") == ""


# ---------------------------------------------------------------- key normalisation


def test_trailing_newline_version_is_refused_by_the_manifest_parser() -> None:
    """`$` in a Python regex also matches *before* a trailing newline.

    `version: |` is the most natural YAML block scalar and yields `"1.2.3\n"`. It used
    to pass the shape check, then `version_key` dropped the non-numeric `"3\n"` segment
    and padded it back to `1.2.0`, so the installer looked up a key that no blocklist
    could ever contain. Anchoring with `\\Z` rejects it at the door.
    """
    with pytest.raises(ManifestError, match="version"):
        parse_manifest(_manifest(version="1.2.3\n"))


def test_trailing_newline_cannot_be_used_to_install_a_blocked_release(tmp_path: Path) -> None:
    """End-to-end form of the above: the bytes must not land on disk."""
    package = _zip(
        {
            "plugin.yaml": (
                "name: demo\nversion: |\n  1.2.3\nentry: main:Demo\n"
                "capabilities:\n  - command\n"
            ),
            "main.py": "class Demo:\n    pass\n",
        }
    )

    with pytest.raises(InstallError):
        install_from_zip(package, tmp_path, blocked={"demo@1.2.3": "凭据泄露"})

    assert not (tmp_path / "demo").exists()


def test_block_key_normalises_the_name_too() -> None:
    """Manifest names are forced lower case; a hand-written blocklist is not.

    `"Demo"` in the blocklist used to produce `Demo@1.2.3`, which could never match the
    `demo@1.2.3` the installer builds from the manifest.
    """
    assert block_key("Demo", "1.2.3") == block_key("demo", "1.2.3")
    assert block_key("  Demo ", "1.2") == "demo@1.2.0"


def test_malformed_blocklist_version_cannot_collide_with_a_real_release() -> None:
    """Junk from a third-party index must not raise, and must not match a release."""
    junk = version_key("1.0.0; rm -rf /")

    assert junk.startswith("?")
    assert junk != version_key("1.0.0")
    assert version_key("") != version_key("0.0.0")


# ---------------------------------------------------------------- failed refresh


@pytest.mark.asyncio
async def test_failed_refresh_does_not_lift_remote_blocks() -> None:
    """A timeout must not silently unblock a version blocked fifteen minutes ago.

    `_fetch` starts from the local list, so caching its failure snapshot replaced the
    last good `blocked` map with local-only. The install endpoint explicitly relies on
    the opposite: a stale cache is used on purpose. Merging preserves every learned
    block while still reporting the fetch failure to the panel.
    """
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, content=_index())

    client = IndexClient(
        "https://example.invalid/plugins.json",
        timeout=1.0,
        transport=httpx.MockTransport(handler),
    )
    first = await client.snapshot()
    assert first.blocked_reason("weather", "1.0.0") == "凭据泄露"

    state["fail"] = True
    second = await client.snapshot(force=True)

    assert not second.available
    assert second.blocked_reason("weather", "1.0.0") == "凭据泄露"
    assert second.to_dict()["blocked"].get("weather@1.0.0") == "凭据泄露"


@pytest.mark.asyncio
async def test_the_index_fetch_ignores_proxy_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S-SUP-12: whoever sets ``HTTPS_PROXY`` must not choose what the index says.

    The rest of the codebase ignores proxy environment variables because a proxy sends
    the request somewhere the in-process allow-list never looked. This client fetches the
    index, its signature and release packages from a host nobody here controls, so it is
    the one place where honouring a proxy hands over the trust anchor.

    Asserted behaviourally, and only in the shape production uses (no injected
    transport): with ``transport=`` given, httpx skips environment-proxy mounts
    altogether, so a mock-transport test cannot tell the two settings apart. Here a real
    listener plays the proxy; if the fetch goes through it, the connection shows up and
    the test fails. The fetch itself is expected to fail — ``example.invalid`` never
    resolves — and that failure is the point: it went direct.
    """
    accepted: list[int] = []

    def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Count the connection and hang up at once. A proxy that never answers would
        # leave the fetch waiting for its own timeout, which turns a clear failure into
        # a slow one; closing immediately makes "it went through the proxy" obvious.
        accepted.append(1)
        writer.close()

    server = await asyncio.start_server(refuse, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{port}")
    try:
        snapshot = await IndexClient(
            "https://example.invalid/plugins.json", timeout=2.0
        ).snapshot()
        # Give a proxy connection (if one were made) time to arrive.
        await asyncio.sleep(0.2)
    finally:
        server.close()
        await server.wait_closed()

    assert snapshot.available is False, "索引应当直连失败，而不是经代理成功"
    assert accepted == [], "索引请求走了环境变量里的代理"


@pytest.mark.asyncio
async def test_broken_local_blocklist_is_visible_in_the_api_payload(tmp_path: Path) -> None:
    """A wheel that lost or corrupted its blocklist used to look like a clean install.

    Only a server-side log line distinguished "nothing is blocked" from "we could not
    read the list of blocked things" — the exact ambiguity an operator must not have to
    resolve after installing a known-bad version.
    """
    bad = tmp_path / "blocked.json"
    bad.write_text("{not json", encoding="utf-8")

    client = IndexClient("", blocklist_path=bad)
    snapshot = await client.snapshot()

    assert any("封禁表" in warning for warning in snapshot.warnings)
    assert any("封禁表" in warning for warning in snapshot.to_dict()["warnings"])
    # Still a warning, not an outage: the catalogue itself is fine.
    assert snapshot.error == ""
