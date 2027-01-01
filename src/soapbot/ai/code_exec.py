"""Container-isolated code execution for the model (``code.run``).

This is the *only* place a model's output can become a process, and it is off by
default. The boundary is a container, not a subprocess: no network, read-only root,
a size-capped tmpfs as the only writable path, dropped capabilities, a non-root uid
and hard memory/CPU/PID/wall-clock limits. The image is chosen by the operator
(``SOAPBOT_CODE_EXEC_IMAGE``); this module never pulls one, so a deployment cannot
silently acquire an image from an untrusted registry.

What this does **not** do: defend against a container escape or a kernel bug. The
operator opts in by naming an image and enabling the tool; the control surface is a
reviewed container image plus the host's own isolation. That is why the default is
off and the documented threat model says so.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import time
import uuid
from typing import Any, ClassVar

from soapbot.core.proc_env import close_process_transport
from soapbot.security.principal import Role

logger = logging.getLogger(__name__)

TOOL_NAME = "code.run"
MAX_OUTPUT_CHARS = 64 * 1024
_SUPPORTED_LANGUAGES = frozenset({"python", "bash"})


class CodeRunError(RuntimeError):
    """The execution surface is unavailable or misconfigured."""


class CodeRunTool:
    """A built-in tool source registered with :class:`PluginToolRegistry`."""

    name = TOOL_NAME
    min_role = Role.ADMIN
    description = (
        "在一次性容器里运行一小段代码（python 或 bash）。无网络、只读根文件系统、"
        "只有 64 MiB 的 /tmp 可写；标准输出最多返回 64 KiB。用于计算/验证，"
        "不要用它访问网络或读写宿主机文件。"
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "language": {"type": "string", "enum": sorted(_SUPPORTED_LANGUAGES)},
            "code": {"type": "string", "minLength": 1, "maxLength": 32 * 1024},
            "stdin": {"type": "string", "maxLength": 16 * 1024},
        },
        "required": ["language", "code"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        runtime: str,
        image: str,
        timeout_s: float = 15.0,
        memory_mb: int = 256,
        cpus: float = 1.0,
    ) -> None:
        if not image:
            raise CodeRunError("code execution needs an explicit image name")
        if runtime not in ("docker", "podman"):
            raise CodeRunError(f"unsupported container runtime {runtime!r}")
        self.runtime = runtime
        self.image = image
        self.timeout_s = float(timeout_s)
        self.memory_mb = int(memory_mb)
        self.cpus = float(cpus)

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    def _command(self, language: str, name: str, code: str) -> list[str]:
        """The container argv. Everything is an explicit argument, never a shell."""
        argv = [
            self.runtime,
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=64m",
            "--memory",
            f"{self.memory_mb}m",
            "--memory-swap",
            f"{self.memory_mb}m",
            "--cpus",
            str(self.cpus),
            "--pids-limit",
            "64",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "65534:65534",
            "--workdir",
            "/tmp",
            self.image,
        ]
        if language == "bash":
            argv += ["bash", "-c", code]
        else:
            argv += ["python3", "-c", code]
        return argv

    async def _remove_container(self, runtime: str, name: str) -> None:
        """Best-effort name-based removal of a container whose client was killed."""
        kill = await asyncio.create_subprocess_exec(
            runtime,
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(kill.wait(), timeout=5)
        finally:
            close_process_transport(kill)

    async def call(
        self, arguments: dict[str, Any], *, principal: Any = None
    ) -> str:
        if principal is None or not principal.authenticated:
            return "错误：没有权限使用该工具。"
        if principal.role.rank < self.min_role.rank:
            return "错误：没有权限使用该工具。"
        language = str(arguments.get("language") or "")
        code = str(arguments.get("code") or "")
        stdin = str(arguments.get("stdin") or "")
        if language not in _SUPPORTED_LANGUAGES:
            return "错误：language 只支持 python 或 bash。"
        if not code.strip():
            return "错误：code 不能为空。"
        if len(code.encode("utf-8")) > 32 * 1024:
            return "错误：code 超过 32 KiB。"
        runtime = shutil.which(self.runtime)
        if runtime is None:
            return "错误：容器运行时不可用。"

        name = f"soapbot-code-{uuid.uuid4().hex[:12]}"
        argv = self._command(language, name, code)
        # The path that was *checked* is the one executed. A bare name is resolved
        # again by the loader, and on Windows that search includes the current
        # directory — the Dart PATH-current-dir class.
        argv[0] = runtime
        started = time.monotonic()
        proc = None
        finished = False
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin.encode("utf-8")), timeout=self.timeout_s
            )
            exit_code: int | None = proc.returncode
            truncated = len(stdout) > MAX_OUTPUT_CHARS or len(stderr) > MAX_OUTPUT_CHARS
            finished = True
        except TimeoutError:
            return json.dumps(
                {
                    "exit_code": None,
                    "stdout": "",
                    "stderr": f"execution exceeded {self.timeout_s:.0f}s",
                    "truncated": False,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
                ensure_ascii=False,
            )
        finally:
            async def _cleanup() -> None:
                if proc is None:
                    # ``create_subprocess_exec`` failed: no container exists to remove.
                    return
                try:
                    if proc.returncode is None:
                        with contextlib.suppress(Exception):
                            proc.kill()
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(proc.wait(), timeout=5.0)
                finally:
                    # Every exit path must close the pipes while the loop is alive.
                    close_process_transport(proc)
                if not finished:
                    # Timeout returned above, or this coroutine was cancelled by the
                    # dispatch layer's own ``wait_for`` — which starts first and so is
                    # the ordinary path when both timeouts equal the tool budget.
                    # Killing the attached CLI client does not stop the container, so
                    # remove it by name.
                    with contextlib.suppress(Exception):
                        await self._remove_container(runtime, name)

            # Shielded as one unit: if a second cancellation lands while waiting for
            # the client to exit, the container removal must still run — it is the
            # step that actually stops a model-written infinite loop.
            with contextlib.suppress(Exception):
                await asyncio.shield(_cleanup())

        duration_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "code.run language=%s exit=%s duration_ms=%d", language, exit_code, duration_ms
        )
        return json.dumps(
            {
                "exit_code": exit_code,
                "stdout": stdout[:MAX_OUTPUT_CHARS].decode("utf-8", "replace"),
                "stderr": stderr[:MAX_OUTPUT_CHARS].decode("utf-8", "replace"),
                "truncated": truncated,
                "duration_ms": duration_ms,
            },
            ensure_ascii=False,
        )
