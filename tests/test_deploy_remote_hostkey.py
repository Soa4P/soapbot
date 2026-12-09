"""Host-key policy of the deploy helper (审计 S-DEP-21).

The helper runs commands as root on the target, and its old default
``StrictHostKeyChecking=accept-new`` pinned whatever key answered the *first*
connection — the same connection that carries the deploy credentials. Strict is now
the default; trust-on-first-use is an explicit ``--accept-new`` with a warning.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_remote.py"


def _module():
    spec = importlib.util.spec_from_file_location("deploy_remote_hostkey", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve their module through sys.modules during exec_module.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run(module, **overrides):
    fields = {
        "host": "example.invalid",
        "user": "root",
        "key": None,
        "directory": "/opt/soapbot",
        "commit": "origin/master",
        "repo": "https://example.invalid/repo.git",
    }
    fields.update(overrides)
    return module.Run(**fields)


def test_host_keys_are_verified_by_default() -> None:
    module = _module()
    argv = module.ssh_command(_run(module), "true")
    assert "StrictHostKeyChecking=yes" in argv
    assert "StrictHostKeyChecking=accept-new" not in argv


def test_trust_on_first_use_is_explicit() -> None:
    module = _module()
    argv = module.ssh_command(_run(module, accept_new=True), "true")
    assert "StrictHostKeyChecking=accept-new" in argv


def test_dry_run_warns_only_when_tofu_was_requested(capsys) -> None:
    module = _module()
    assert module.main(["--host", "example.invalid", "--dry-run"]) == 0
    assert "accept-new" not in capsys.readouterr().err.lower()

    assert module.main(["--host", "example.invalid", "--dry-run", "--accept-new"]) == 0
    assert "--accept-new" in capsys.readouterr().err
