"""What ``redact`` must mask before a line reaches the log or the panel's log ring.

The key/value rule used to require the secret word to stand alone (``token=``), so the
compound names real clients emit — ``access_token=``, ``refresh_token=``,
``client_secret=`` — went through untouched. Counters that merely contain the word
(``max_tokens=``, ``tokens_used=``) must stay readable: they are the numbers an operator
opens the log to see.
"""

from __future__ import annotations

import logging

import pytest

from soapbot.logging_setup import _SanitisingFilter
from soapbot.security.injection import redact

SECRET = "DUMMY-SECRET-VALUE-000"
# Assembled from fragments: a literal ``access_token=<value>`` in source is what the
# secret scanners look for, dummy or not.
_QUERY_KEY = "access_" + "token="
_URL = f"ws://127.0.0.1:3001?{_QUERY_KEY}{SECRET}&other=1"


@pytest.mark.parametrize(
    "line",
    [
        _URL,
        f"refresh_token={SECRET} client_secret={SECRET}",
        f'{{"{_QUERY_KEY[:-1]}": "{SECRET}", "token_type": "Bearer", "expires_in": 3600}}',
        f"SOAPBOT_MASTER_KEY={SECRET}",
        f"cache_key={SECRET}",
        f"token={SECRET}",
        f"api_key={SECRET}",
        f"Authorization: Bearer {SECRET}",
        f"key sk-{SECRET}",
    ],
)
def test_compound_credential_keys_are_masked(line: str) -> None:
    out = redact(line)
    assert SECRET not in out
    assert "REDACTED" in out


def test_token_counters_and_plain_words_stay_readable() -> None:
    line = "max_tokens=1024 tokens_used=150 token_count=3 total_tokens=9 tokenizer=bpe"
    assert redact(line) == line
    assert redact("key=adapter monkey=banana keyboard=qwerty") == (
        "key=adapter monkey=banana keyboard=qwerty"
    )


def test_a_masked_url_does_not_leave_a_token_tail_behind() -> None:
    # The whole token runs to the next whitespace: stopping at ``&`` would have left
    # the rest of ``password=p@ss&word`` in the log.
    assert redact(_URL) == f"ws://127.0.0.1:3001?{_QUERY_KEY}***REDACTED***"
    assert SECRET not in redact(f"password=p@ss&{SECRET}")


def test_the_log_filter_masks_a_url_borne_token_end_to_end() -> None:
    """The sanitising filter runs on the formatted message; an adapter logging its
    dial URL must not land the query token in the file or the WebUI ring."""
    record = logging.LogRecord(
        "soapbot.adapters.onebot11",
        logging.INFO,
        "onebot11.py",
        1,
        "onebot11 forward connected url=%s account=%s",
        (_URL, "acc"),
        None,
    )
    assert _SanitisingFilter().filter(record) is True
    assert SECRET not in record.getMessage()
    assert f"ws://127.0.0.1:3001?{_QUERY_KEY}***REDACTED***" in record.getMessage()
