"""Optional at-rest encryption for backup archives.

The archive carries ``secret.key``/``jwt.key``/``.env``; the passphrase layer exists for
copies that leave the host's permission model (USB, rsync target, cloud folder). These
tests pin the properties that make it usable rather than decorative:

* off by default (empty passphrase keeps the plain zip);
* scrypt + AES-256-GCM round-trips across chunk boundaries;
* a wrong passphrase, a flipped byte, a dropped record or trailing data are all refused;
* the sidecar is checked against the ciphertext, the manifest against the plaintext;
* rotation and listing treat ``.zip`` and ``.zip.enc`` the same;
* the passphrase never appears in the archive bytes or the sidecar.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from soapbot.backup import (
    BackupError,
    create_backup,
    list_backups,
    restore_backup,
    rotate_backups,
    verify_backup,
)
from soapbot.backup_crypto import (
    CHUNK_SIZE,
    MAGIC,
    BackupCryptoError,
    decrypt_file,
    encrypt_file,
    is_encrypted,
)

PASSPHRASE = "correct horse battery staple"


def _payload(size: int) -> bytes:
    return bytes((index * 31 + 7) % 251 for index in range(size))


def test_encryption_round_trips_across_chunk_boundaries(tmp_path: Path) -> None:
    source = tmp_path / "plain.bin"
    source.write_bytes(_payload(CHUNK_SIZE * 2 + 12345))
    sealed = tmp_path / "sealed.enc"

    encrypt_file(source, sealed, PASSPHRASE)

    assert is_encrypted(sealed)
    assert sealed.read_bytes()[: len(MAGIC)] == MAGIC
    assert PASSPHRASE.encode() not in sealed.read_bytes()
    restored = tmp_path / "restored.bin"
    decrypt_file(sealed, restored, PASSPHRASE)
    assert restored.read_bytes() == source.read_bytes()


def test_a_wrong_passphrase_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "plain.bin"
    source.write_bytes(b"hello")
    sealed = tmp_path / "sealed.enc"
    encrypt_file(source, sealed, PASSPHRASE)

    with pytest.raises(BackupCryptoError, match="口令"):
        decrypt_file(sealed, tmp_path / "out.bin", "another long passphrase")
    assert not (tmp_path / "out.bin").exists()


def test_a_flipped_byte_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "plain.bin"
    source.write_bytes(_payload(4096))
    sealed = tmp_path / "sealed.enc"
    encrypt_file(source, sealed, PASSPHRASE)
    body = bytearray(sealed.read_bytes())
    body[-1] ^= 0x01
    sealed.write_bytes(bytes(body))

    with pytest.raises(BackupCryptoError):
        decrypt_file(sealed, tmp_path / "out.bin", PASSPHRASE)


def test_a_truncated_file_is_refused(tmp_path: Path) -> None:
    """Dropping the terminator record must not yield a shorter-but-valid archive."""
    source = tmp_path / "plain.bin"
    source.write_bytes(_payload(1024))
    sealed = tmp_path / "sealed.enc"
    encrypt_file(source, sealed, PASSPHRASE)
    body = sealed.read_bytes()
    # The terminator is the last record: drop its trailing 16-byte sealed header.
    sealed.write_bytes(body[:-20])

    with pytest.raises(BackupCryptoError):
        decrypt_file(sealed, tmp_path / "out.bin", PASSPHRASE)


def test_trailing_garbage_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "plain.bin"
    source.write_bytes(b"x")
    sealed = tmp_path / "sealed.enc"
    encrypt_file(source, sealed, PASSPHRASE)
    sealed.write_bytes(sealed.read_bytes() + b"extra")

    with pytest.raises(BackupCryptoError):
        decrypt_file(sealed, tmp_path / "out.bin", PASSPHRASE)


def test_a_short_passphrase_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "plain.bin"
    source.write_bytes(b"x")

    with pytest.raises(BackupCryptoError, match="至少"):
        encrypt_file(source, tmp_path / "sealed.enc", "short")


def _data_dir(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    (root / "secret.key").write_bytes(b"k" * 32)
    (root / "notes.txt").write_text("hello", encoding="utf-8")
    return root


def test_create_backup_writes_an_encrypted_archive_only(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)

    report = create_backup(data, tmp_path / "backups", passphrase=PASSPHRASE, keep=0)

    assert report.path.name.endswith(".zip.enc")
    assert is_encrypted(report.path)
    assert not report.path.with_suffix(".zip").exists(), "the plaintext zip must not survive"
    assert PASSPHRASE.encode() not in report.path.read_bytes()
    sidecar = report.path.with_suffix(report.path.suffix + ".sha256")
    assert sidecar.is_file()
    assert PASSPHRASE not in sidecar.read_text(encoding="utf-8")

    entries = list_backups(tmp_path / "backups")
    assert entries and entries[0]["encrypted"] is True


def test_verify_needs_the_passphrase_for_an_encrypted_archive(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    report = create_backup(data, tmp_path / "backups", passphrase=PASSPHRASE, keep=0)

    manifest = verify_backup(report.path, passphrase=PASSPHRASE)
    assert manifest["encrypted"] is True
    assert manifest["encryption"] == "scrypt+aes-256-gcm"

    with pytest.raises(BackupError, match="加密备份"):
        verify_backup(report.path)
    with pytest.raises(BackupError, match="口令"):
        verify_backup(report.path, passphrase="definitely wrong passphrase")


def test_restore_dry_run_accepts_an_encrypted_archive(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    report = create_backup(data, tmp_path / "backups", passphrase=PASSPHRASE, keep=0)
    target = tmp_path / "target"
    target.mkdir()

    result = restore_backup(
        report.path, target, dry_run=True, passphrase=PASSPHRASE
    )
    assert result["dry_run"] is True

    with pytest.raises(BackupError, match="加密备份"):
        restore_backup(report.path, target, dry_run=True)


def test_rotation_counts_both_plain_and_encrypted(tmp_path: Path) -> None:
    out = tmp_path / "backups"
    out.mkdir()
    for index in range(3):
        (out / f"soapbot-backup-2026-12-1{index}.zip").write_bytes(b"z")
        (out / f"soapbot-backup-2026-12-1{index}.zip.sha256").write_text("x\n")
        (out / f"soapbot-backup-2026-12-2{index}.zip.enc").write_bytes(b"e")
        (out / f"soapbot-backup-2026-12-2{index}.zip.enc.sha256").write_text("y\n")

    removed = rotate_backups(out, keep=3)

    archives = sorted(
        path.name for path in out.iterdir() if path.name.endswith((".zip", ".zip.enc"))
    )
    assert len(removed) == 3
    assert len(archives) == 3
    # Names sort by timestamp, so the three newest are the encrypted pair range.
    assert all(name.endswith(".enc") for name in archives)
