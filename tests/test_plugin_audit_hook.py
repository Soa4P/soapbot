"""The PEP 578 hook in the resident plugin worker: it records, it does not block.

The static AST audit (``plugins/audit.py``) refuses banned spellings before load. This
hook is the other half — what actually ran — and the tests below pin the three
properties that make it safe to leave on: it reports the events the static audit could
not see, it reports each event once, and it never makes the audited operation fail.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap

from soapbot.plugins.supervisor import _CHILD_WORKER

BEGIN = "# -- audit-hook (observe-only) --"
END = "# -- audit-hook end --"


def _hook_source() -> str:
    start = _CHILD_WORKER.index(BEGIN) + len(BEGIN)
    end = _CHILD_WORKER.index(END)
    return textwrap.dedent(_CHILD_WORKER[start:end])


def test_the_worker_installs_the_hook_before_it_loads_plugin_code() -> None:
    """Order matters: a hook installed after the plugin import misses the import."""
    text = _CHILD_WORKER
    assert "sys.addaudithook(_audit_hook)" in text
    hook_at = text.index("sys.addaudithook(_audit_hook)")
    load_at = text.index("spec.loader.exec_module(mod)")
    assert hook_at < load_at, "the hook must exist before the plugin module is executed"


def _run_probe(body: str, tmp_path=None) -> dict:
    """Execute the real hook snippet in a fresh interpreter with a stubbed ``_send``.

    The probe is a *file*, not ``-c``: ``-c`` code has the synthetic filename
    ``<string>``, which is exactly what the hook reports as generated code — the probe
    would flag itself and hide what it was meant to measure.
    """
    import pathlib
    import tempfile

    script = "\n".join(
        [
            "import json, sys",
            "sent = []",
            "def _send(msg):",
            "    sent.append(msg)",
            _hook_source(),
            body,
            'print(json.dumps({"sent": sent, "counts": _audit_counts}))',
        ]
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "probe.py"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-I", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_a_dynamic_banned_import_is_reported() -> None:
    """``importlib``-style dynamic imports are exactly what the AST scan cannot see."""
    result = _run_probe("__import__('pick' + 'le')")
    assert "import:pickle" in result["counts"]
    messages = [m["message"] for m in result["sent"]]
    assert "plugin audit: import:pickle" in messages
    assert all(m["level"] == "warning" for m in result["sent"])


def test_eval_is_counted_but_not_logged() -> None:
    """``exec`` is scored, never reported: the stdlib evals generated code too.

    ``namedtuple``/``enum``/``dataclasses`` all call ``eval``, so importing ``socket``
    is enough to produce one. A log line per occurrence would train operators to ignore
    the audit channel; the count is kept for a post-mortem that needs it.
    """
    result = _run_probe("eval('1')\neval('2')")
    assert result["counts"]["exec"] == 2
    assert result["sent"] == []


def test_the_hook_does_not_break_the_audited_operation(tmp_path) -> None:
    """Observe-only means the value comes back and the import succeeds."""
    script = "\n".join(
        [
            "import sys",
            "def _send(msg):",
            "    raise RuntimeError('the channel is closed — the hook must swallow this')",
            _hook_source(),
            "assert eval('1 + 1') == 2",
            "__import__('pickle')",
            "print('survived')",
        ]
    )
    path = tmp_path / "probe.py"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(path)], capture_output=True, text=True, encoding="utf-8"
    )
    assert proc.returncode == 0, proc.stderr
    assert "survived" in proc.stdout


def test_ordinary_imports_are_not_reported() -> None:
    """``os`` and ``socket`` are imported by httpx; flagging them would flag every plugin."""
    result = _run_probe("import os, socket")
    assert result["sent"] == []
    # `namedtuple` inside selectors evals generated code, so `exec` is counted — that
    # is exactly why it is counted rather than reported.
    assert set(result["counts"]) <= {"exec"}
