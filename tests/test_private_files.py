"""Secret files are never written *through* a symlink.

The directory mode is the primary control (``doctor`` checks ``data/`` recursively), but
the write itself can carry a second lock: ``O_NOFOLLOW``. If a directory's permissions
regress to group/other-writable, a symlink planted at a known key path would otherwise
redirect the secret into a file the attacker chose. These tests pin the refusal, so the
"the directory should be 0700" assumption is not the only thing standing there.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from soapbot.security.files import write_private_file

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="O_NOFOLLOW is a POSIX flag; Windows uses ACLs"
)


def test_a_symlink_at_the_destination_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("untouched", encoding="utf-8")
    link = tmp_path / "jwt.key"
    link.symlink_to(real)

    with pytest.raises(OSError):
        write_private_file(link, b"attacker-chosen destination")

    assert real.read_text(encoding="utf-8") == "untouched"


def test_a_regular_secret_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "secret.key"
    write_private_file(path, b"secret")

    assert path.read_bytes() == b"secret"
    assert path.stat().st_mode & 0o077 == 0


def test_the_fernet_key_writer_refuses_a_symlink(tmp_path: Path) -> None:
    """The master key has its own writer (it predates ``write_private_file``)."""
    from soapbot.security.crypto import SecretBox

    real = tmp_path / "real.bin"
    real.write_bytes(b"untouched")
    link = tmp_path / "secret.key"
    link.symlink_to(real)

    with pytest.raises(OSError):
        SecretBox._write_key_file(link, b"new key")

    assert real.read_bytes() == b"untouched"
