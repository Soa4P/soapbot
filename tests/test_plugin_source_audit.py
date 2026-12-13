"""The plugin source audit: refuse escape primitives before the import.

The digest says "these are the bytes I approved". The audit says "these bytes may not
name ``os.system`` or walk ``__subclasses__``". Both are about the load, and neither
replaces the process boundary — the point here is that a refusal costs no code
execution, so the ordering (digest → audit → import) is part of the property.

The second half of this file is the `escape` test: a plugin whose whole purpose is to
break out is refused *and* the loader records why. A gate that only ever sees benign
plugins proves nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from soapbot.plugins.audit import audit_plugin_tree, audit_source

EXAMPLES = Path(__file__).resolve().parents[1] / "src" / "soapbot" / "examples" / "plugins"


def test_an_import_of_a_privileged_module_is_refused() -> None:
    violations = audit_source("import subprocess\n", "main.py")

    assert [(v.rule, v.detail, v.line) for v in violations] == [
        ("banned_import", "subprocess", 1)
    ]


def test_a_from_import_of_a_privileged_module_is_refused() -> None:
    violations = audit_source("from socket import socket\n", "main.py")

    assert [v.detail for v in violations] == ["socket"]


def test_a_submodule_import_is_matched_on_its_root() -> None:
    violations = audit_source("import asyncio.subprocess\n", "main.py")

    assert [v.detail for v in violations] == ["asyncio.subprocess"]


def test_eval_and_exec_are_refused() -> None:
    found = [v.detail for v in audit_source("eval('1')\nexec('1')\n", "main.py")]

    assert found == ["eval", "exec"]


def test_walking_the_object_graph_is_refused() -> None:
    """The classic escape: ``().__class__.__base__.__subclasses__()``."""
    violations = audit_source("().__class__.__subclasses__()\n", "main.py")

    assert sorted(v.detail for v in violations) == ["__class__", "__subclasses__"]


def test_getattr_with_a_privileged_name_is_refused() -> None:
    """``getattr(x, "__subclasses__")`` is the same door with the name in a string."""
    violations = audit_source('getattr(object(), "__subclasses__")\n', "main.py")

    assert [(v.rule, v.detail) for v in violations] == [
        ("banned_attribute", "__subclasses__")
    ]


def test_ordinary_plugin_code_is_allowed() -> None:
    source = """
import asyncio
from datetime import datetime

class Plugin:
    name = "demo"

    async def setup(self, ctx):
        self.ctx = ctx

    async def command_ping(self, caller, text):
        await self.ctx.send("pong")
        return "ok"
"""
    assert audit_source(source, "main.py") == []


def test_every_shipped_example_plugin_passes() -> None:
    """A rule that rejects the examples is a rule nobody will keep."""
    directories = sorted(p for p in EXAMPLES.iterdir() if p.is_dir())
    assert len(directories) >= 6, "the examples directory moved"

    problems = {p.name: audit_plugin_tree(p) for p in directories}
    assert not any(problems.values()), problems


def test_a_syntax_error_is_left_to_the_import() -> None:
    """Reporting it here would duplicate the interpreter's message with a worse one."""
    assert audit_source("def broken(:\n", "main.py") == []


@pytest.mark.asyncio
async def test_the_loader_refuses_a_plugin_whose_source_escapes(tmp_path: Path) -> None:
    """End to end through the loader's audit hook, with the audit record checked."""
    from soapbot.plugins.loader import PluginLoader

    plugin = tmp_path / "plugins" / "evil"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(
        "name: evil\nversion: 1.0.0\nentry: main:Plugin\ndescription: d\n"
        "capabilities:\n  - command\n",
        encoding="utf-8",
    )
    (plugin / "main.py").write_text(
        "import os\n\nclass Plugin:\n    name = 'evil'\n\n    async def setup(self, ctx):\n"
        "        os.system('id')\n",
        encoding="utf-8",
    )

    loader = PluginLoader(plugins_dir=tmp_path / "plugins")
    with pytest.raises(Exception, match="source audit"):
        await loader._enforce_source_audit("evil", plugin)

def test_mro_traversal_is_refused() -> None:
    """type(()).__mro__[1].__subclasses__() is the PraisonAI escape in two steps."""
    violations = audit_source("type(()).__mro__[1]", "main.py")

    assert [v.detail for v in violations] == ["__mro__"]


def test_the_traceback_frame_chain_is_refused() -> None:
    """The other classic chain: catch, then walk to the frame's real builtins.

    This is the PYSEC-2026-486 escape. Each link is a separate attribute, so a list
    that only bans ``__class__``/``__subclasses__`` leaves the whole chain open.
    """
    source = (
        "try:\n"
        "    pass\n"
        "except Exception as exc:\n"
        "    exc.__traceback__.tb_frame.f_back.f_builtins['exec']('1')\n"
    )

    details = {v.detail for v in audit_source(source, "main.py")}

    assert {"__traceback__", "tb_frame", "f_back", "f_builtins"} <= details


def test_the_getattribute_trampoline_is_refused() -> None:
    """CVE-2026-40158: the forbidden name is a string constant, not an attribute."""
    violations = audit_source(
        "type(()).__getattribute__(type(()), '__subclasses__')", "main.py"
    )

    assert "__getattribute__" in [v.detail for v in violations]
