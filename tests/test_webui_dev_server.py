"""The web build's two supply-chain edges: the dev server and the package names.

Vite's dev server evaluates modules and serves files from disk; it must stay on
loopback. Its default is loopback today, but a default is not a decision — and a
`--host 0.0.0.0` added to the `dev` script would silently widen it. The config is
pinned and the scripts are checked so neither can drift alone.

The second edge is typosquatting: packages such as `@vite-tab/tab` or
`@vite-pro/vite-ui` copy a real project's metadata and run a loader from their CLI
entry. This repository's web build uses `vite` and `@vitejs/plugin-vue`; anything
else whose name contains "vite" is a change that needs review, not an install.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEBUI = ROOT / "webui"

#: The only "vite-ish" packages this project may name. `vitest` is Vite's test runner
#: and `@vitest/*` its internals; both are first-party.
VITE_PACKAGES = frozenset({"vite", "vitest"})
VITE_SCOPES = ("@vitejs/", "@vitest/")


def test_the_dev_server_is_bound_to_loopback() -> None:
    config = (WEBUI / "vite.config.ts").read_text(encoding="utf-8")
    assert "host: '127.0.0.1'" in config, "the dev server must name its loopback host"
    assert "preview:" in config and config.count("host: '127.0.0.1'") >= 2, (
        "the preview server is a separate file-serving path and must also bind loopback"
    )

    scripts = json.loads((WEBUI / "package.json").read_text(encoding="utf-8")).get(
        "scripts", {}
    )
    offenders = [f"{name}: {command}" for name, command in scripts.items() if "--host" in command]
    assert offenders == [], f"a script overrides the loopback bind: {offenders}"


def test_no_vite_lookalike_package_is_named() -> None:
    package = json.loads((WEBUI / "package.json").read_text(encoding="utf-8"))
    named = {
        *package.get("dependencies", {}),
        *package.get("devDependencies", {}),
    }
    suspicious = sorted(
        name
        for name in named
        if "vite" in name.lower()
        and name.lower() not in VITE_PACKAGES
        and not name.startswith(VITE_SCOPES)
    )
    assert suspicious == [], f"review these before installing: {suspicious}"
