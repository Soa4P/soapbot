"""The update-manifest generator must refuse rather than publish something wrong.

Each refusal here maps to a failure that would otherwise ship silently: an unsigned
entry the shell must reject, a stale installer behind a bumped version, a truncated
upload, or a manifest that rolls clients backwards. The happy path is asserted too —
a generator that refuses everything would pass the negative tests alone.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_update_manifest as gen  # noqa: E402

VERSION = "0.1.0"

#: A real minisign signature is base64 of the whole signature document; the generator
#: only needs it to decode, so a short but valid payload is enough to prove acceptance
#: without inventing a key.
SIGNATURE = base64.b64encode(b"untrusted comment: signature from minisign secret key\n").decode()


def _artifact(tmp_path: Path, *, name: str = f"soapbot_{VERSION}_x64-setup.exe", magic: bytes = b"MZ") -> Path:
    path = tmp_path / name
    path.write_bytes(magic + b"\x00" * 64)
    return path


def _sig(artifact: Path, text: str = SIGNATURE) -> Path:
    path = artifact.with_name(artifact.name + ".sig")
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_signature_refuses_and_writes_nothing(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path)

    with pytest.raises(gen.ManifestError, match=r"\.sig"):
        gen.build(artifact, VERSION)

    assert not (tmp_path / "latest.json").exists()


def test_empty_signature_is_refused(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path)
    _sig(artifact, "   \n")

    with pytest.raises(gen.ManifestError, match="为空"):
        gen.build(artifact, VERSION)


def test_signature_must_be_base64(tmp_path: Path) -> None:
    """A `.sig` that is not the bundler's output (a path, an error message) is caught
    here instead of failing signature verification on the user's machine."""
    artifact = _artifact(tmp_path)
    _sig(artifact, "not base64 !! ###")

    with pytest.raises(gen.ManifestError, match="base64"):
        gen.build(artifact, VERSION)


def test_artifact_version_must_match(tmp_path: Path) -> None:
    """The stale-installer mistake: bumped version, old package in the bundle dir."""
    artifact = _artifact(tmp_path, name="soapbot_0.0.9_x64-setup.exe")
    _sig(artifact)

    with pytest.raises(gen.ManifestError, match="不一致"):
        gen.build(artifact, VERSION)


def test_non_executable_artifact_is_refused(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path, magic=b"PK")
    _sig(artifact)

    with pytest.raises(gen.ManifestError, match="MZ"):
        gen.build(artifact, VERSION)


def test_happy_path_writes_a_complete_entry(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path)
    artifact.touch()
    _sig(artifact)

    out = gen.build(artifact, VERSION, notes="修复了一些问题")

    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["version"] == VERSION
    assert manifest["notes"] == "修复了一些问题"
    assert manifest["pub_date"].endswith("Z") and "T" in manifest["pub_date"]
    entry = manifest["platforms"]["windows-x86_64"]
    assert entry["signature"] == SIGNATURE
    assert entry["url"] == (
        f"https://github.com/Soa4P/soapbot/releases/download/v{VERSION}/{artifact.name}"
    )


def test_downgrade_over_an_existing_manifest_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "latest.json"
    out.write_text(json.dumps({"version": "0.2.0"}), encoding="utf-8")
    artifact = _artifact(tmp_path)
    _sig(artifact)

    with pytest.raises(gen.ManifestError, match="拒绝"):
        gen.build(artifact, VERSION, out=out)

    assert json.loads(out.read_text(encoding="utf-8"))["version"] == "0.2.0"


def test_downgrade_is_allowed_when_explicitly_requested(tmp_path: Path) -> None:
    out = tmp_path / "latest.json"
    out.write_text(json.dumps({"version": "0.2.0"}), encoding="utf-8")
    artifact = _artifact(tmp_path)
    _sig(artifact)

    gen.build(artifact, VERSION, out=out, allow_downgrade=True)

    assert json.loads(out.read_text(encoding="utf-8"))["version"] == VERSION


def test_a_corrupt_existing_manifest_does_not_block_the_replacement(tmp_path: Path) -> None:
    out = tmp_path / "latest.json"
    out.write_text("{ this is not json", encoding="utf-8")
    artifact = _artifact(tmp_path)
    _sig(artifact)

    gen.build(artifact, VERSION, out=out)

    assert json.loads(out.read_text(encoding="utf-8"))["version"] == VERSION


def test_cli_reports_the_refusal_and_exits_non_zero(tmp_path: Path) -> None:
    """The build pipeline keys off the exit status, so the refusal must not look like
    success — printing a message and returning 0 would publish nothing and pass CI."""
    artifact = _artifact(tmp_path)

    assert gen.main(["--artifact", str(artifact), "--version", VERSION]) == 2
    assert not (tmp_path / "latest.json").exists()


def test_cli_writes_the_manifest_on_success(tmp_path: Path) -> None:
    artifact = _artifact(tmp_path)
    _sig(artifact)

    assert gen.main(["--artifact", str(artifact), "--version", VERSION]) == 0
    assert (tmp_path / "latest.json").is_file()
