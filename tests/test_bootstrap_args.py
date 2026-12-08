"""``bootstrap.ps1``/``.sh`` 的两个参数面：unit 名与监听地址（审计 S-DEP-24）。

The installer interpolates ``--unit`` into ``/etc/systemd/system/<name>.service`` and
passes it to ``schtasks``. It used to accept the string as typed, so a ``../`` or a
path separator in the name writes (or overwrites) a file outside the unit directory.
A name that cannot be represented as one path component is refused before anything
runs.

``--host`` is different: a non-loopback bind is a legitimate deployment, so the fix
is a warning on stderr rather than a refusal. Silently printing
``http://10.0.0.5:6185`` as if it were local is what this pins against.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bootstrap.py"


def _module():
    spec = importlib.util.spec_from_file_location("soapbot_bootstrap", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ordinary_unit_names_are_accepted() -> None:
    boot = _module()
    for name in ("soapbot", "soapbot-2", "soapbot_second", "soapbot@10"):
        assert boot.validate_unit_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "../evil",
        "a/b",
        "a\\b",
        "..",
        "",
        " leading",
        "trailing ",
        "x" * 65,
        "semi;colon",
    ],
)
def test_a_unit_name_that_cannot_be_one_path_component_is_refused(name: str) -> None:
    boot = _module()
    with pytest.raises(SystemExit) as exc:
        boot.validate_unit_name(name)
    assert exc.value.code == 1


def test_a_non_loopback_host_is_announced(capsys) -> None:
    boot = _module()
    boot.warn_host("10.0.0.5")
    err = capsys.readouterr().err
    assert "10.0.0.5" in err and "warning" in err.lower()

    boot.warn_host("127.0.0.1")
    assert "warning" not in capsys.readouterr().err.lower()
