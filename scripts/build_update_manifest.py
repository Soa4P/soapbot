"""Assemble the Tauri updater manifest for a signed desktop build.

Why this exists
---------------
Tauri's updater needs one JSON document next to the installer:

    {"version": "0.1.0",
     "pub_date": "2026-12-06T00:00:00Z",
     "platforms": {"windows-x86_64": {"signature": "…", "url": "…"}}}

and everything that goes wrong here is *silent* at runtime: a manifest naming a package
that was never uploaded 404s, a manifest whose signature is missing makes the shell fall
back to "no update", and a manifest pointing at a build of a different version installs
the wrong one. So the generator is deliberately narrow and refuses to write anything it
cannot verify:

1. **No `.sig` means no manifest.** The signature is produced by the bundler while the
   private key is in memory; if the file is absent the build was unsigned, and publishing
   an unsigned entry would advertise an update the shell must reject.
2. **The artifact must carry the advertised version** in its bundle name
   (``soapbot_0.1.0_x64-setup.exe``). A stale installer next to a bumped `tauri.conf.json`
   is the most common release mistake, and it is invisible until a user "updates" to the
   same build.
3. **The artifact must be a PE** (``MZ``). Truncated uploads otherwise download and fail
   at install, on the user's machine, after the app has already restarted.
4. **No downgrade over an existing manifest** without an explicit flag: `releases/latest`
   serves whatever is attached to the newest release, but a manifest committed into an
   older one must not roll clients backwards.

Usage::

    python scripts/build_update_manifest.py \\
        --artifact soapbot_0.1.0_x64-setup.exe --version 0.1.0 --notes "…"

Writes ``latest.json`` beside the artifact (override with ``--out``). The private key is
never read here — signing happened during the bundle step, and this script only carries
the resulting signature across.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

#: The release the shell polls (`plugins.updater.endpoints` in `tauri.conf.json`). Assets
#: are attached to the tag matching the version, so the URL must name that tag — the
#: endpoint resolves `latest` to whichever release is newest at check time.
REPO_URL = "https://github.com/Soa4P/soapbot/releases/download"

PLATFORM = "windows-x86_64"

#: Bundle naming from `tauri build`: `soapbot_<version>_x64-setup.exe`.
BUNDLE_NAME = re.compile(r"^soapbot_(?P<version>[0-9][0-9A-Za-z.\-]*)_x64-setup\.exe$")

SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-]+)?$")


class ManifestError(RuntimeError):
    """A refusal. The message is what the operator sees; no manifest was written."""


def _read_signature(artifact: Path) -> str:
    sig_path = artifact.with_name(artifact.name + ".sig")
    if not sig_path.is_file():
        raise ManifestError(
            f"缺少签名文件 {sig_path.name}：这次构建未签名，不能生成更新清单"
            "（设置 TAURI_SIGNING_PRIVATE_KEY 后重新打包，或不要发布更新）"
        )
    raw = sig_path.read_text(encoding="utf-8").strip()
    if not raw:
        raise ManifestError(f"签名文件 {sig_path.name} 为空")
    try:
        base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ManifestError(
            f"签名文件 {sig_path.name} 不是合法 base64（{exc}）；"
            "它应当是 Tauri 打包器产出的 .sig 原文"
        ) from exc
    return raw


def _check_artifact(artifact: Path, version: str) -> None:
    match = BUNDLE_NAME.match(artifact.name)
    if match is None:
        raise ManifestError(
            f"安装包名 {artifact.name!r} 不符合 soapbot_<version>_x64-setup.exe，无法确认版本"
        )
    if match.group("version") != version:
        raise ManifestError(
            f"安装包版本 {match.group('version')} 与清单版本 {version} 不一致："
            "很可能是旧产物配了新的 tauri.conf.json"
        )
    with artifact.open("rb") as handle:
        magic = handle.read(2)
    if magic != b"MZ":
        raise ManifestError(f"{artifact.name} 不是 Windows 可执行文件（缺 MZ 头），上传可能被截断")


def _pub_date(artifact: Path) -> str:
    """The artifact's mtime in RFC 3339, as Tauri expects.

    File mtime rather than "now": the manifest describes a build, and rebuilding the
    manifest later must not claim the package is newer than it is. Sub-second precision
    is dropped because the updater only compares at day granularity in its UI.
    """
    stamp = datetime.fromtimestamp(artifact.stat().st_mtime, tz=UTC)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _previous_version(out: Path) -> str | None:
    if not out.is_file():
        return None
    try:
        return str(json.loads(out.read_text(encoding="utf-8")).get("version", "")) or None
    except (json.JSONDecodeError, OSError):
        # A corrupt manifest must not block the replacement — it is about to be
        # overwritten by one this script can verify.
        return None


def _version_key(version: str) -> tuple[int, ...]:
    core = version.split("-")[0].split("+")[0]
    return tuple(int(part) for part in core.split("."))


def build(
    artifact: Path,
    version: str,
    *,
    out: Path | None = None,
    notes: str = "",
    allow_downgrade: bool = False,
) -> Path:
    if not SEMVER.match(version):
        raise ManifestError(f"版本 {version!r} 不是 semver")
    if not artifact.is_file():
        raise ManifestError(f"安装包不存在：{artifact}")

    _check_artifact(artifact, version)
    signature = _read_signature(artifact)

    target = out or artifact.with_name("latest.json")
    previous = _previous_version(target)
    if previous and not allow_downgrade and _version_key(previous) > _version_key(version):
        raise ManifestError(
            f"{target.name} 已是 {previous}，拒绝用 {version} 覆盖（确需回滚请加 --allow-downgrade）"
        )

    manifest = {
        "version": version,
        "notes": notes,
        "pub_date": _pub_date(artifact),
        "platforms": {
            PLATFORM: {
                "signature": signature,
                "url": f"{REPO_URL}/v{version}/{artifact.name}",
            }
        },
    }
    target.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return target


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="生成 Tauri 更新清单 latest.json")
    parser.add_argument("--artifact", required=True, type=Path, help="NSIS 安装包路径")
    parser.add_argument("--version", required=True, help="发布版本（必须与包名一致）")
    parser.add_argument("--out", type=Path, default=None, help="输出路径，默认安装包同目录")
    parser.add_argument("--notes", default="", help="更新说明，原样进入清单")
    parser.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="允许覆盖为更低版本（回滚时使用）",
    )
    args = parser.parse_args(argv)

    try:
        target = build(
            args.artifact,
            args.version,
            out=args.out,
            notes=args.notes,
            allow_downgrade=args.allow_downgrade,
        )
    except ManifestError as exc:
        print(f"拒绝生成：{exc}", file=sys.stderr)
        return 2

    manifest = json.loads(target.read_text(encoding="utf-8"))
    entry = manifest["platforms"][PLATFORM]
    print(f"已写入 {target}")
    print(f"  version  {manifest['version']}")
    print(f"  pub_date {manifest['pub_date']}")
    print(f"  url      {entry['url']}")
    print(f"  signature {entry['signature'][:24]}…（{len(entry['signature'])} 字符）")
    print("把安装包、.sig 与 latest.json 一起附加到同一 release。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
