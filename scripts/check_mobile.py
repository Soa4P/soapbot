"""Static gate for the Flutter client's publish-time self-harm.

The mobile app ships as a binary that anyone can unpack. Three mistakes survive every
build, every widget test and every `flutter analyze`, because none of them is a compile
error:

1. **Token storage in ``SharedPreferences``.** It is an unencrypted plist on iOS and an
   XML file on Android, so a rooted or jailbroken device reads the session cookie
   directly. The app uses ``flutter_secure_storage`` (Keychain / Keystore); this gate
   keeps a later "just read it from prefs" from silently undoing that.
2. **``badCertificateCallback``.** The only thing callers do with it here would be
   returning ``true``, which turns HTTPS into an unauthenticated channel: readable and
   modifiable by anyone on the path. A private CA belongs in a ``SecurityContext``.
3. **``JavaScriptChannel``.** Registering one gives the loaded page a callable bridge
   into Dart. The app has no webview today; if one is added, the channel decision needs
   a review, not a default.

The app does permit cleartext HTTP on purpose (the panel is usually a LAN address with
no certificate; see ``network_security_config.xml``). This gate does not second-guess
that documented trade — it only closes the three routes that turn a *configured* HTTPS
panel into a plaintext one.

Findings print ``file:line`` plus the line that matched. Exit code is non-zero on any
finding; there is no warning tier, because each of these is a one-line fix.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MOBILE = ROOT / "mobile"

#: (needle, rule id, message). Matched against each non-comment line of every Dart
#: source and against ``pubspec.yaml`` (dependencies are where a package shows up
#: before it is imported).
FORBIDDEN: tuple[tuple[str, str, str], ...] = (
    (
        "shared_preferences",
        "mobile.plaintext_storage",
        "令牌不能存 SharedPreferences（iOS 明文 plist / Android 明文 XML）。"
        "用 flutter_secure_storage 的 Keychain/Keystore",
    ),
    (
        "badCertificateCallback",
        "mobile.tls_disabled",
        "不要定义 badCertificateCallback：让它通过等于关闭证书校验。"
        "私有 CA 应加入 SecurityContext",
    ),
    (
        "JavaScriptChannel",
        "mobile.js_bridge",
        "给 webview 注册 JS 通道等于把 Dart 回调暴露给页面内容；"
        "加载第三方内容时不得注册",
    ),
)

#: Files scanned for the needles above. ``pubspec.yaml`` is included so a dependency
#: added in preparation for one of these does not wait for the first import.
SCAN_SUFFIXES = (".dart", ".yaml")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str
    source: str

    def render(self) -> str:
        return f"[FAIL] {self.rule} {self.path}:{self.line}  {self.message}\n       {self.source}"


def _is_comment(stripped: str) -> bool:
    """True for a line whose *content* is a comment.

    Deliberately cheap: doc comments mentioning ``badCertificateCallback`` (to explain
    that it is banned) must not fail the gate. A trailing ``// ...`` after code is not
    handled; no such line exists and guessing wrong in that direction would hide a real
    use rather than create a false alarm.
    """
    return stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*")


def scan_text(text: str, path: str) -> list[Finding]:
    """Findings in one file's text, with 1-based line numbers."""
    findings: list[Finding] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or _is_comment(stripped):
            continue
        for needle, rule, message in FORBIDDEN:
            if needle in line:
                findings.append(Finding(path, number, rule, message, stripped[:160]))
                break  # one finding per line: two needles for one API is one defect
    return findings


def sources(mobile: Path) -> list[Path]:
    lib = mobile / "lib"
    files = (
        [p for p in lib.rglob("*") if p.suffix in SCAN_SUFFIXES] if lib.is_dir() else []
    )
    pubspec = mobile / "pubspec.yaml"
    if pubspec.is_file():
        files.append(pubspec)
    return sorted(files)


def check(mobile: Path = MOBILE) -> list[Finding]:
    findings: list[Finding] = []
    for path in sources(mobile):
        relative = path.relative_to(mobile).as_posix()
        findings.extend(scan_text(path.read_text(encoding="utf-8", errors="replace"), relative))
    return findings


def main(argv: list[str] | None = None) -> int:
    # The findings are Chinese, so a cp1252 console would raise UnicodeEncodeError
    # before the gate could report anything. `check_console_encoding.py` fails CI on
    # exactly this, which is why the guard is here rather than remembered per script.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    findings = check()
    if not findings:
        print(
            f"[ok  ] mobile  扫描 {len(sources(MOBILE))} 个文件：无明文存储、无关闭 TLS、"
            "无 JS 通道"
        )
        return 0
    for finding in findings:
        print(finding.render())
    print(f"\nmobile 静态门禁：{len(findings)} 项失败")
    return 1


if __name__ == "__main__":
    sys.exit(main())
