"""The mobile gate has to fail on the three mistakes it exists for, and not on prose.

A static gate that only ever prints `[ok]` is indistinguishable from no gate. Each test
below builds a throwaway tree with one defect and asserts the finding names the file and
line; the last one asserts that a doc comment *mentioning* a banned API does not fail
(the app's own comment explains why `badCertificateCallback` is banned, and a gate that
forbade writing that sentence would be deleted rather than fixed).
"""

from __future__ import annotations

from pathlib import Path

from scripts.check_mobile import check, scan_text


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return tmp_path


def test_the_real_app_passes() -> None:
    assert check() == []


def test_shared_preferences_is_reported_with_a_line_number(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"lib/main.dart": "import 'package:flutter/material.dart';\n"
                          "import 'package:shared_preferences/shared_preferences.dart';\n"},
    )

    findings = check(root)

    assert len(findings) == 1
    assert findings[0].rule == "mobile.plaintext_storage"
    assert findings[0].path == "lib/main.dart"
    assert findings[0].line == 2


def test_disabling_certificate_checks_is_reported(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"lib/api.dart": "client.badCertificateCallback = (cert, host, port) => true;\n"},
    )

    findings = check(root)

    assert [f.rule for f in findings] == ["mobile.tls_disabled"]
    assert findings[0].line == 1


def test_a_js_channel_is_reported(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"lib/view.dart": "controller.addJavaScriptChannel(\n  'bridge',\n"
                          "  onMessageReceived: (m) => handle(m.message),\n);\n"},
    )

    findings = check(root)

    assert [f.rule for f in findings] == ["mobile.js_bridge"]
    assert findings[0].line == 1


def test_mentions_inside_comments_do_not_fail() -> None:
    text = (
        "/// Never set badCertificateCallback here: it would disable verification.\n"
        "// SharedPreferences is not used for tokens (see main.dart).\n"
        "* JavaScriptChannel is also banned.\n"
    )
    assert scan_text(text, "lib/notes.dart") == []


def test_the_dependency_list_is_scanned_too(tmp_path: Path) -> None:
    """A package added to pubspec before the first import must not wait for the import."""
    root = _tree(
        tmp_path,
        {
            "lib/main.dart": "void main() {}\n",
            "pubspec.yaml": "dependencies:\n  shared_preferences: ^2.2.0\n",
        },
    )

    findings = check(root)

    assert [f.rule for f in findings] == ["mobile.plaintext_storage"]
    assert findings[0].path == "pubspec.yaml"
