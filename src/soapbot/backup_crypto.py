"""Optional at-rest encryption for backup archives.

Why this exists
---------------
A backup archive carries ``secret.key``, ``jwt.key`` and ``.env`` — it is the master
key, not "just data" (see ``backup.py``). Permissions protect it on the host; they do
not protect a copy on a USB stick, an rsync target or a cloud folder. This module adds
an **opt-in** passphrase layer for exactly that case:

* off unless ``SOAPBOT_BACKUP_PASSPHRASE`` is set — an unconfigured install keeps the
  plain zip it has always produced;
* the passphrase is read from the environment at call time and never written to a
  file, a log line, the manifest or the sidecar;
* the archive stays *local*: this is encryption at rest, not an upload feature. The
  project's rule "backups do not upload themselves" is unchanged.

Format
------
A small stream format rather than one-shot ``AESGCM`` over the whole file, because a
backup can be hundreds of megabytes and reading it into memory is how a restore host
starts swapping.

``SOAPBOTBK1`` | salt(16) | nonce_prefix(8) | records…

Each record is ``type(1) | counter(4 BE) | length(4 BE) | ciphertext``. The key is
``scrypt(passphrase, salt)``; each record is AES-256-GCM with nonce
``nonce_prefix+counter`` and AAD ``magic|type|counter``. A final empty record
(``type=1``) marks the end, so a truncated file is detected instead of decrypting to
a shorter archive that still looks valid.

Boundary: this protects a *copy at rest*. It does not protect a host that is already
compromised while the process runs (the passphrase is in its environment), and it is
not a substitute for controlling who can read the backup directory.
"""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"SOAPBOTBK1"
SALT_SIZE = 16
NONCE_PREFIX_SIZE = 8
TAG_SIZE = 16
CHUNK_SIZE = 1 << 20
#: Short passphrases are a configuration mistake, not a preference: refuse rather than
#: write an archive whose protection is decorative.
MIN_PASSPHRASE_CHARS = 12
#: scrypt cost. n=2^14 keeps a create/restore well under a second on a laptop while
#: making an offline guess of the passphrase cost memory as well as time.
SCRYPT_N = 1 << 14
SCRYPT_R = 8
SCRYPT_P = 1
_RECORD = struct.Struct(">BII")
_HEADER_SIZE = len(MAGIC) + SALT_SIZE + NONCE_PREFIX_SIZE


class BackupCryptoError(RuntimeError):
    """Encryption or decryption failed; the message is operator-facing."""


def is_encrypted(path: Path) -> bool:
    """True when the file starts with this format's magic (a cheap, unambiguous test)."""
    try:
        with Path(path).open("rb") as handle:
            return handle.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    if len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise BackupCryptoError(
            f"备份口令至少 {MIN_PASSPHRASE_CHARS} 个字符（SOAPBOT_BACKUP_PASSPHRASE）"
        )
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=32,
    )


def _aad(kind: int, counter: int) -> bytes:
    return MAGIC + bytes([kind]) + counter.to_bytes(4, "big")


def encrypt_file(source: Path, destination: Path, passphrase: str) -> None:
    """Encrypt ``source`` into ``destination`` (written 0600, atomically replaced)."""
    source = Path(source)
    destination = Path(destination)
    salt = os.urandom(SALT_SIZE)
    prefix = os.urandom(NONCE_PREFIX_SIZE)
    cipher = AESGCM(_derive_key(passphrase, salt))

    fd, temp_name = tempfile.mkstemp(suffix=".enc-tmp", dir=str(destination.parent))
    os.close(fd)
    temp = Path(temp_name)
    try:
        with source.open("rb") as reader, temp.open("wb") as writer:
            writer.write(MAGIC + salt + prefix)
            counter = 0
            while True:
                chunk = reader.read(CHUNK_SIZE)
                if not chunk:
                    break
                sealed = cipher.encrypt(prefix + counter.to_bytes(4, "big"), chunk, _aad(0, counter))
                writer.write(_RECORD.pack(0, counter, len(sealed)))
                writer.write(sealed)
                counter += 1
            # Terminator: an empty record under a different AAD. Without it, dropping
            # trailing records yields a file that decrypts cleanly into a shorter
            # archive — a truncation that looks like a valid backup.
            sealed = cipher.encrypt(prefix + counter.to_bytes(4, "big"), b"", _aad(1, counter))
            writer.write(_RECORD.pack(1, counter, len(sealed)))
            writer.write(sealed)
            writer.flush()
            os.fsync(writer.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, destination)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def decrypt_file(source: Path, destination: Path, passphrase: str) -> None:
    """Decrypt ``source`` into ``destination``; raises on a wrong key or any tampering."""
    source = Path(source)
    destination = Path(destination)
    fd, temp_name = tempfile.mkstemp(suffix=".dec-tmp", dir=str(destination.parent))
    os.close(fd)
    temp = Path(temp_name)
    try:
        with source.open("rb") as reader, temp.open("wb") as writer:
            header = reader.read(_HEADER_SIZE)
            if len(header) != _HEADER_SIZE or header[: len(MAGIC)] != MAGIC:
                raise BackupCryptoError("不是加密的 soapbot 备份（文件头不对）")
            salt = header[len(MAGIC) : len(MAGIC) + SALT_SIZE]
            prefix = header[len(MAGIC) + SALT_SIZE :]
            cipher = AESGCM(_derive_key(passphrase, salt))

            expected = 0
            finished = False
            while not finished:
                head = reader.read(_RECORD.size)
                if len(head) != _RECORD.size:
                    raise BackupCryptoError("备份文件被截断（缺少结束记录）")
                kind, counter, length = _RECORD.unpack(head)
                if counter != expected:
                    raise BackupCryptoError("备份文件记录顺序不对（被重排或损坏）")
                if length < TAG_SIZE or length > CHUNK_SIZE + TAG_SIZE:
                    raise BackupCryptoError("备份文件记录长度不对（被篡改）")
                sealed = reader.read(length)
                if len(sealed) != length:
                    raise BackupCryptoError("备份文件被截断")
                try:
                    plain = cipher.decrypt(
                        prefix + counter.to_bytes(4, "big"), sealed, _aad(kind, counter)
                    )
                except InvalidTag as exc:
                    raise BackupCryptoError(
                        "备份口令不对，或文件被改动过；无法解密"
                    ) from exc
                if kind == 1:
                    if plain:
                        raise BackupCryptoError("备份文件的结束记录异常")
                    finished = True
                else:
                    writer.write(plain)
                expected += 1
            if reader.read(1):
                raise BackupCryptoError("备份文件在结束记录之后还有多余数据")
            writer.flush()
            os.fsync(writer.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, destination)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
