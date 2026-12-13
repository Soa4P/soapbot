"""Static audit of plugin source, run before the code is imported.

The digest chain answers "is this the package I approved". It says nothing about
"what can this code do", and the answer today is "whatever its OS user can". The
capability approvals gate the *host* surfaces (send, http, storage...), but a plugin
that calls ``os.system`` or walks ``().__class__.__base__.__subclasses__()`` never
asks the host for anything — it goes around it.

This module closes that gap at the earliest point: the source is parsed (not
executed) and refused if it names an escape primitive. Two properties make the
position matter:

* it runs **before** the import, so a refusal costs no code execution;
* it sees the syntax a plugin author wrote, not the objects a runtime ``__builtins__``
  swap would have to guess at. Stubbing ``__builtins__`` is famously bypassable
  (``()._ _class_ _._ _base_ _._ _subclasses_ _()`` reaches ``os._wrap_close``); a
  parse of the source has no such path.

It is not a sandbox. A determined author can compute a name from strings; the runtime
``sys.meta_path`` hook in the worker covers dynamic imports, and process isolation
still carries the real boundary. This is the cheap layer that makes the common forms
fail loudly instead of depending on nobody writing them.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

#: Modules whose *name* is enough to leave the capability model: each one either
#: spawns a process, opens a socket, loads a shared object, or hands out the
#: interpreter's own internals. Plugins reach the host through ``ctx`` (storage, send,
#: http, qzone, bilibili...), which is what the approvals are attached to.
BANNED_MODULES = frozenset(
    {
        "ctypes",
        "importlib",
        "marshal",
        "mmap",
        "multiprocessing",
        "os",
        "pathlib",
        "pickle",
        "pty",
        "resource",
        "shutil",
        "signal",
        "socket",
        "socketserver",
        "subprocess",
        "sys",
        "tempfile",
    }
)

#: Submodules that are dangerous on their own even though their root package is fine.
#: ``asyncio`` stays importable (plugins are async); ``asyncio.subprocess`` spawns.
BANNED_EXACT_MODULES = frozenset({"asyncio.subprocess"})

#: Builtins that turn data into code, or reach the filesystem without a capability.
BANNED_CALLS = frozenset({"__import__", "compile", "eval", "exec", "open"})

#: Attributes used to walk from any object back to the interpreter's internals. The
#: classic escape starts at ``().__class__``; the rest are the same door under other
#: names (frames, globals, builtins, code objects, module loaders). The frame chain
#: (``__traceback__ → tb_frame → f_back → f_builtins``) and ``__getattribute__`` (the
#: trampoline that turns an attribute name into a string constant) are included
#: because a list that stops at ``__class__`` is the "main path hardened, the copy lost
#: the key entries" pattern: the escape uses whichever name the list forgot.
BANNED_ATTRIBUTES = frozenset(
    {
        "__base__",
        "__bases__",
        "__builtins__",
        "__class__",
        "__code__",
        "__getattribute__",
        "__globals__",
        "__loader__",
        "__mro__",
        "__self__",
        "__spec__",
        "__subclasses__",
        "__traceback__",
        "cr_frame",
        "f_back",
        "f_builtins",
        "f_code",
        "f_globals",
        "f_locals",
        "gi_frame",
        "tb_frame",
        "tb_next",
    }
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    detail: str

    def render(self) -> str:
        return f"{self.path}:{self.line} {self.rule} ({self.detail})"


def _module_root(name: str) -> str:
    return name.split(".", 1)[0]


def audit_tree(tree: ast.AST, path: str) -> list[Violation]:
    """Violations in one parsed module, in source order."""
    found: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (
                    _module_root(alias.name) in BANNED_MODULES
                    or alias.name in BANNED_EXACT_MODULES
                ):
                    found.append(
                        Violation(path, node.lineno, "banned_import", alias.name)
                    )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _module_root(module) in BANNED_MODULES or module in BANNED_EXACT_MODULES:
                found.append(Violation(path, node.lineno, "banned_import", module))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in BANNED_CALLS:
                found.append(Violation(path, node.lineno, "banned_call", func.id))
            elif isinstance(func, ast.Name) and func.id == "getattr":
                # ``getattr(x, "__subclasses__")`` is the same door with the name in a
                # string, so the literal form is checked too. A computed name is left to
                # the runtime import hook and the process boundary.
                second = node.args[1] if len(node.args) > 1 else None
                if (
                    isinstance(second, ast.Constant)
                    and isinstance(second.value, str)
                    and second.value in BANNED_ATTRIBUTES
                ):
                    found.append(
                        Violation(path, node.lineno, "banned_attribute", second.value)
                    )
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRIBUTES:
            found.append(Violation(path, node.lineno, "banned_attribute", node.attr))
    return found


def audit_source(source: str, path: str) -> list[Violation]:
    """Violations in one module's text. A syntax error is not a violation here —
    the import will fail on its own and report the same line."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return audit_tree(tree, path)


def audit_plugin_tree(directory: Path) -> list[Violation]:
    """Every ``.py`` under a plugin directory, in a stable order."""
    found: list[Violation] = []
    for path in sorted(Path(directory).rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        found.extend(audit_source(text, path.name))
    return found
