"""Windows 任务/停止脚本：命令行不进 cmd 解析，shell 用全路径（审计 S-DEP-22/26）。

``stop-panel.bat`` 会把每个 python 进程的命令行拿出来判断是不是本面板。旧写法是
``echo %%c | findstr``——``echo`` 是 cmd 内建命令，命令行快照里出现 ``&`` 或 ``|``
时，后半段会被当成第二条命令执行（一次「停止面板」变成任意命令执行）。现在匹配在
PowerShell 里做，只回一个固定 token，bat 只比较 token。

``harden-windows.ps1`` 注册的计划任务用裸 ``cmd.exe``。启动时任务不继承交互式
PATH，名字解析成哪个二进制取决于服务账户的环境；全路径是持久化任务应有的形状。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STOP_BAT = ROOT / "stop-panel.bat"
HARDEN = ROOT / "scripts" / "harden-windows.ps1"


def test_stop_panel_never_echoes_a_command_line_into_cmd() -> None:
    text = STOP_BAT.read_text(encoding="utf-8")
    assert not re.search(r"echo\s+%%[a-z]", text, re.IGNORECASE), (
        "a process command line must never reach cmd's parser as an echo argument"
    )
    # The match happens inside PowerShell and the bat compares a fixed token.
    assert "'match'" in text
    assert "soapbot\\.cli" in text


def test_harden_registers_the_shell_by_full_path() -> None:
    text = HARDEN.read_text(encoding="utf-8")
    assert "-Execute 'cmd.exe'" not in text
    assert "Join-Path $env:SystemRoot 'System32\\cmd.exe'" in text
