"""`.env` 是行式格式：人格 ID 不是一个「字符串参数」，是一行（审计 S-AIM-06）。

`POST /api/admin/personas/binding` 把「群号:人格ID」拼进 `SOAPBOT_GROUP_PERSONAS`。
ID 的成员校验只在有卡可查时执行；一张卡都没有时（`known` 为空），任何字符串都被原样
写进 `.env`——包括带换行的 `foo\\nSOAPBOT_OWNER_IDS=攻击者QQ`。写侧（`rewrite_env`）
现在会拒绝多行值，读侧（handler 的 ID 形状校验）给出干净的 400；两层都要钉住。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException

from soapbot.api.admin import _parse_persona_pairs
from soapbot.core.config_write import rewrite_env, write_env_updates


def test_rewrite_env_refuses_a_value_that_is_more_than_one_line() -> None:
    with pytest.raises(ValueError, match="single line"):
        rewrite_env(
            "SOAPBOT_LOG_LEVEL=INFO\n",
            {"SOAPBOT_GROUP_PERSONAS": "123:alice\nSOAPBOT_OWNER_IDS=999"},
        )


def test_the_file_is_untouched_when_the_value_is_refused(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("SOAPBOT_LOG_LEVEL=INFO\n", encoding="utf-8")

    with pytest.raises(ValueError):
        write_env_updates(path, {"SOAPBOT_GROUP_PERSONAS": "1:x\nSOAPBOT_ADMIN_IDS=7"})

    assert path.read_text(encoding="utf-8") == "SOAPBOT_LOG_LEVEL=INFO\n"


def test_valid_pairs_are_normalised() -> None:
    assert _parse_persona_pairs("123:alice；456:bob-2.1", set(), "zh-CN") == [
        "123:alice",
        "456:bob-2.1",
    ]


def test_a_chinese_id_still_binds() -> None:
    """The docs call Chinese ids "technically possible, discouraged" — keep it true.

    The injection fix only has to reject what breaks the line/pair format; rejecting
    non-ASCII would silently break existing cards whose id is Chinese.
    """
    assert _parse_persona_pairs("123:默认人格", set(), "zh-CN") == ["123:默认人格"]


@pytest.mark.parametrize(
    "raw",
    [
        "123:ok\nSOAPBOT_OWNER_IDS=999",
        "123:ok\r\nSOAPBOT_OWNER_IDS=999",
        "123:../escape",
        "123:a b",
        "123:",
        "123:" + "x" * 65,
        "123:a\tb",
    ],
)
def test_an_id_that_cannot_be_one_env_token_is_refused(raw: str) -> None:
    """`known` is empty on purpose: that is the state the old check skipped."""
    with pytest.raises(HTTPException) as exc:
        _parse_persona_pairs(raw, set(), "zh-CN")
    assert exc.value.status_code == 400


def test_an_unknown_id_is_still_refused_when_cards_exist() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_persona_pairs("123:ghost", {"alice"}, "zh-CN")
    assert exc.value.status_code == 400
