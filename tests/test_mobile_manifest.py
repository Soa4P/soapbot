"""Release APK manifest: networking exists outside debug (审计 S-FE-08).

Flutter's template declares ``INTERNET`` only in ``src/debug`` and ``src/profile``.
That is correct for the tool's hot reload and wrong for the shipping app: a release
build of the panel client had no network permission at all, so every request failed
with a socket error nobody could see in development.

The network-security-config pins the second half of the finding: Android 9+ blocks
cleartext HTTP by default, and a self-hosted panel on a LAN is usually plain http.
The policy is stated in one file rather than inherited from a platform default.

These are presence checks on two repository files, deliberately without an XML
parser: the contract is "this element with this attribute is declared", and a full
parse would add entity-expansion surface for no extra signal.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "mobile" / "android" / "app" / "src" / "main" / "AndroidManifest.xml"
CONFIG = (
    ROOT / "mobile" / "android" / "app" / "src" / "main" / "res" / "xml"
    / "network_security_config.xml"
)


def _read(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert len(text) < 64 * 1024, f"{path.name} is unexpectedly large"
    lowered = text.lower()
    assert "<!doctype" not in lowered and "<!entity" not in lowered, (
        f"{path.name} must not carry a DTD"
    )
    return text


def test_the_release_manifest_declares_internet() -> None:
    assert '<uses-permission android:name="android.permission.INTERNET"/>' in _read(MAIN)


def test_the_application_points_at_the_network_security_config() -> None:
    assert 'android:networkSecurityConfig="@xml/network_security_config"' in _read(MAIN)


def test_the_config_states_its_cleartext_policy() -> None:
    config = _read(CONFIG)
    assert '<base-config cleartextTrafficPermitted="true">' in config
    assert '<certificates src="system"/>' in config, "no private CA is added silently"
