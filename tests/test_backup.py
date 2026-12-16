"""Backup/restore: roundtrip, integrity, rotation, traversal, single implementation.

The roundtrip test carries the same insight as its dsh-backup reference: a test that
only asserts "the file came back" passes just as well when the restore was a no-op —
so it writes a marker AFTER the backup and proves the restore removed it (the restore
returned the *backed-up* state, not the accidental current one).

The format is the one the deployment timer already produces (zip + ``manifest.json``),
because that is what production archives are; the tar.gz writer this module used to
have is gone (audit S-DEP-12). Two tests below exist specifically for that migration:
the shim entry points must still accept the deployment's command line, and an archive
written by the old ``scripts/backup.py`` (no extra data/ members) must still restore.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

from soapbot.backup import (
    BACKUP_DIR_NAME,
    BackupError,
    create_backup,
    list_backups,
    restore_backup,
    rotate_backups,
    verify_backup,
)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """A data directory shaped like a real one: db, key material, config, plugins."""
    d = tmp_path / "data"
    (d / "config").mkdir(parents=True)
    (d / "plugins" / "demo").mkdir(parents=True)
    (d / "secret.key").write_text("key-material", encoding="utf-8")
    (d / "config" / "providers.yaml").write_text("providers: []", encoding="utf-8")
    (d / "plugins" / "demo" / "main.py").write_text("# demo", encoding="utf-8")
    _real_db(d / "soapbot.db")
    return d


def _real_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS marker (v TEXT)")
        conn.commit()
    finally:
        conn.close()


def _set_marker(path: Path, marker: str) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS marker (v TEXT)")
        conn.execute("DELETE FROM marker")
        conn.execute("INSERT INTO marker VALUES (?)", (marker,))
        conn.commit()
    finally:
        conn.close()


def _marker(path: Path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [row[0] for row in conn.execute("SELECT v FROM marker")]
    finally:
        conn.close()


def _members(archive: Path) -> list[str]:
    with zipfile.ZipFile(archive) as handle:
        return handle.namelist()


def test_roundtrip_restore_returns_the_backed_up_state(data_dir: Path) -> None:
    """备份 → 再写一个 marker → 恢复 → marker 必须消失（恢复的是备份态，不是碰巧的现态）。"""
    _real_db(data_dir / "soapbot.db")
    report = create_backup(data_dir)
    archive = report.path

    conn = sqlite3.connect(str(data_dir / "soapbot.db"))
    try:
        conn.execute("INSERT INTO marker VALUES ('post-backup')")
        conn.commit()
    finally:
        conn.close()

    restored = restore_backup(archive, data_dir, keep=3)
    assert restored["restored"] is True
    assert restored["pre_restore_snapshot"].startswith("soapbot-backup-")

    check = sqlite3.connect(str(data_dir / "soapbot.db"))
    try:
        rows = check.execute("SELECT v FROM marker").fetchall()
    finally:
        check.close()
    assert rows == [], "post-backup marker survived the restore"


def test_no_stray_sqlite_sidecars_are_left_behind(data_dir: Path) -> None:
    """A snapshot copy leaves ``-wal``/``-shm`` beside it.

    Measured on the deployment: two stray files per backup accumulated in the output
    directory, and they look like archives to anyone listing it.
    """
    create_backup(data_dir)
    leftovers = [
        p.name for p in (data_dir / BACKUP_DIR_NAME).iterdir() if p.name.endswith(("-wal", "-shm"))
    ]
    assert leftovers == [], leftovers


def test_archive_is_a_zip_with_a_manifest(data_dir: Path) -> None:
    """The converged format: zip + manifest, not tar.gz + sidecar-only."""
    archive = create_backup(data_dir).path
    assert archive.suffix == ".zip"
    members = _members(archive)
    assert "manifest.json" in members
    assert "data/soapbot.db" in members
    assert "data/secret.key" in members
    assert "data/config/providers.yaml" in members
    assert "data/plugins/demo/main.py" in members, "plugins live under data/ and must travel"
    assert not any(m.startswith(f"data/{BACKUP_DIR_NAME}/") for m in members), "backups 不递归"

    with zipfile.ZipFile(archive) as handle:
        manifest = json.loads(handle.read("manifest.json"))
    assert manifest["format"] == 2
    assert isinstance(manifest["schema_version"], int)
    # The manifest is what makes substitution detectable; every listed member is hashed.
    assert set(manifest["checksums"]) == set(manifest["files"])
    assert (
        manifest["checksums"]["data/soapbot.db"]
        == hashlib.sha256(zipfile.ZipFile(archive).read("data/soapbot.db")).hexdigest()
    )


def test_live_wal_database_is_consistent(data_dir: Path) -> None:
    """在线备份 API：未 checkpoint 的 WAL 内容也进归档。"""
    conn = sqlite3.connect(str(data_dir / "soapbot.db"))
    try:
        conn.execute("INSERT INTO marker VALUES ('wal-write')")
        conn.commit()  # 留在 WAL 里，不 checkpoint
    finally:
        conn.close()

    archive = create_backup(data_dir).path
    body = zipfile.ZipFile(archive).read("data/soapbot.db")
    staging = data_dir / BACKUP_DIR_NAME / "inspect"
    staging.mkdir()
    (staging / "soapbot.db").write_bytes(body)
    check = sqlite3.connect(str(staging / "soapbot.db"))
    try:
        rows = check.execute("SELECT v FROM marker").fetchall()
    finally:
        check.close()
    assert rows == [("wal-write",)]


def test_verify_detects_tampering(data_dir: Path) -> None:
    archive = create_backup(data_dir).path
    verify_backup(archive)  # 完整时通过

    # Rewrite the archive with the database substituted but the manifest left intact:
    # a zip CRC would be happy, the manifest must not be. The sidecar is removed so
    # this exercises the *manifest* layer; the next test covers the sidecar layer.
    substituted = b"tampered-database-bytes"
    tampered = archive.with_name("tampered.zip")
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(tampered, "w") as target:
        for item in source.infolist():
            body = source.read(item.filename)
            if item.filename == "data/soapbot.db":
                body = substituted
            target.writestr(item, body)
    # ``tampered.zip`` has no sidecar, which is refused by default; the override lets
    # the check reach the *manifest* layer, which must still catch the substitution.
    with pytest.raises(BackupError, match=r"不一致|校验失败"):
        verify_backup(tampered, allow_unverified=True)


def test_verify_detects_a_rewritten_manifest(data_dir: Path) -> None:
    """Both checks matter: rewriting the digest to match a substituted file passes the
    per-file check and is caught by the sidecar."""
    archive = create_backup(data_dir).path
    with zipfile.ZipFile(archive) as handle:
        entries = [(item, handle.read(item.filename)) for item in handle.infolist()]
    forged_db = b"not a database"
    rebuilt = archive.with_name("forged.zip")
    with zipfile.ZipFile(rebuilt, "w") as target:
        for item, body in entries:
            if item.filename == "data/soapbot.db":
                body = forged_db
            elif item.filename == "manifest.json":
                manifest = json.loads(body)
                manifest["checksums"]["data/soapbot.db"] = hashlib.sha256(forged_db).hexdigest()
                body = json.dumps(manifest).encode()
            target.writestr(item, body)
    # No sidecar: refused by default, because deleting the sidecar is the cheapest way
    # to make a forgery pass. Under the operator override the per-file check *passes*,
    # which is exactly why the sidecar exists.
    with pytest.raises(BackupError, match="sha256"):
        verify_backup(rebuilt)
    verify_backup(rebuilt, allow_unverified=True)
    # With a sidecar copied from the original archive the digest mismatches, and the
    # override never skips a recorded digest (it only skips the MAC/authenticity step).
    copied_sidecar = rebuilt.with_suffix(rebuilt.suffix + ".sha256")
    copied_sidecar.write_text(
        f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  forged.zip\n", encoding="utf-8"
    )
    with pytest.raises(BackupError, match="不一致"):
        verify_backup(rebuilt)
    with pytest.raises(BackupError, match="不一致"):
        verify_backup(rebuilt, allow_unverified=True)


def test_rotation_keeps_n(data_dir: Path) -> None:
    for _ in range(5):
        create_backup(data_dir, keep=3)
    backups = data_dir / BACKUP_DIR_NAME
    archives = list(backups.glob("soapbot-backup-*.zip"))
    sidecars = list(backups.glob("*.sha256"))
    assert len(archives) == 3
    assert len(sidecars) == 3
    removed = rotate_backups(backups, keep=1)
    assert len(removed) == 2
    assert len(list(backups.glob("*.zip"))) == 1


def test_restore_dry_run_touches_nothing(data_dir: Path) -> None:
    archive = create_backup(data_dir).path
    before = sorted(p.name for p in data_dir.rglob("*"))
    report = restore_backup(archive, data_dir, dry_run=True)
    assert report["dry_run"] is True
    assert report["members"]
    after = sorted(p.name for p in data_dir.rglob("*"))
    assert before == after, "dry-run 改动了数据目录"


def test_restore_refuses_an_archive_with_an_escaping_member(data_dir: Path) -> None:
    """A backup arrives from somewhere else; entries are attacker-influenced input,
    exactly like an uploaded plugin package."""
    archive = create_backup(data_dir).path
    with zipfile.ZipFile(archive) as handle:
        db = handle.read("data/soapbot.db")
    evil = data_dir.parent / "evil.zip"
    checksums = {"data/soapbot.db": hashlib.sha256(db).hexdigest()}
    with zipfile.ZipFile(evil, "w") as handle:
        handle.writestr("data/soapbot.db", db)
        handle.writestr("data/../../escape.txt", b"owned")
        handle.writestr(
            "manifest.json",
            json.dumps(
                {
                    "tool": "soapbot-backup",
                    "format": 2,
                    "created_at": 0,
                    "schema_version": 0,
                    "files": ["data/soapbot.db", "data/../../escape.txt"],
                    "checksums": checksums,
                }
            ),
        )
    # Hand-built archive without a sidecar: the override lets the traversal check run.
    with pytest.raises(BackupError, match=r"越界|路径"):
        restore_backup(evil, data_dir, allow_unverified=True)


def test_restore_refuses_an_undeclared_member_root(data_dir: Path) -> None:
    archive = create_backup(data_dir).path
    with zipfile.ZipFile(archive) as handle:
        entries = [(item, handle.read(item.filename)) for item in handle.infolist()]
    sneaky = data_dir.parent / "sneaky.zip"
    with zipfile.ZipFile(sneaky, "w") as handle:
        for item, body in entries:
            handle.writestr(item, body)
        handle.writestr("etc/cron.d/backdoor", b"* * * * * root id")
    with pytest.raises(BackupError, match="未声明"):
        restore_backup(sneaky, data_dir, allow_unverified=True)


def test_restore_accepts_an_archive_from_the_deployment_shim_shape(data_dir: Path) -> None:
    """A zip produced by the timer's shape (db + keys + config only, no plugins dir)
    must still restore under the explicit override: that is what exists on disk from
    before this change, and it carries no sidecar."""
    archive = data_dir.parent / "timer-shape.zip"
    body = (data_dir / "soapbot.db").read_bytes()
    checksums = {
        "data/soapbot.db": hashlib.sha256(body).hexdigest(),
        "data/secret.key": hashlib.sha256(b"key-material").hexdigest(),
    }
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("data/soapbot.db", body)
        handle.writestr("data/secret.key", b"key-material")
        handle.writestr(
            "manifest.json",
            json.dumps(
                {
                    "tool": "soapbot-backup",
                    "format": 2,
                    "created_at": 0,
                    "schema_version": 0,
                    "files": list(checksums),
                    "checksums": checksums,
                }
            ),
        )
    with pytest.raises(BackupError, match="sha256"):
        restore_backup(archive, data_dir)
    restored = restore_backup(archive, data_dir, allow_unverified=True)
    assert restored["restored"] is True
    assert (data_dir / "secret.key").read_text(encoding="utf-8") == "key-material"


def test_restore_without_config_leaves_config_alone(data_dir: Path, tmp_path: Path) -> None:
    config = tmp_path / "outside-config"
    config.mkdir()
    (config / "providers.yaml").write_text("changed-after-backup: true", encoding="utf-8")
    archive = create_backup(data_dir, config_dir=config).path
    (config / "providers.yaml").write_text("current: true", encoding="utf-8")
    restore_backup(archive, data_dir, config_dir=config, with_config=False)
    assert (config / "providers.yaml").read_text(encoding="utf-8") == "current: true"


def test_schema_from_the_future_is_refused(data_dir: Path) -> None:
    archive = create_backup(data_dir).path
    with zipfile.ZipFile(archive) as handle:
        entries = [(item, handle.read(item.filename)) for item in handle.infolist()]
    rebuilt = data_dir.parent / "from-the-future.zip"
    with zipfile.ZipFile(rebuilt, "w") as handle:
        for item, body in entries:
            if item.filename == "manifest.json":
                manifest = json.loads(body)
                manifest["schema_version"] = 9999
                body = json.dumps(manifest).encode()
            handle.writestr(item, body)
    with pytest.raises(BackupError, match="schema_version"):
        restore_backup(rebuilt, data_dir, allow_unverified=True)


def test_a_backup_whose_snapshot_fails_integrity_check_is_not_produced(
    data_dir: Path, tmp_path: Path, monkeypatch
) -> None:
    """``integrity_check`` must run at backup time, not only at restore.

    The online backup API copies a corrupt source faithfully, and every byte-level
    check downstream (sidecar, manifest digests) would certify the same corruption.
    Failing here is the only point where "this backup is usable" is measured rather
    than assumed — and it must leave no archive behind for an operator to trust.
    """
    from soapbot import backup as backup_module

    def _corrupt(_path: Path) -> None:
        raise BackupError("备份中的数据库完整性检查失败：database disk image is malformed")

    monkeypatch.setattr(backup_module, "_assert_sqlite_ok", _corrupt)
    out = tmp_path / "out"

    with pytest.raises(BackupError, match="完整性检查失败"):
        create_backup(data_dir, out)

    assert list(out.glob("*.zip")) == [], "失败的备份不应留下归档"


def test_list_backups_newest_first_with_digest(data_dir: Path) -> None:
    first = create_backup(data_dir).path
    second = create_backup(data_dir).path
    entries = list_backups(data_dir / BACKUP_DIR_NAME)
    assert [e["name"] for e in entries] == [second.name, first.name]
    assert all(isinstance(e["sha256"], str) and len(e["sha256"]) == 64 for e in entries)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_archive_and_sidecar_are_owner_only(data_dir: Path) -> None:
    """归档含 secret.key——世界可读的备份 = 主密钥公开（S-DEP-06 同款缺口）。"""
    import stat as stat_module

    archive = create_backup(data_dir).path
    assert archive.parent.stat().st_mode & 0o777 == 0o700
    assert archive.stat().st_mode & 0o777 == 0o600
    sidecar = archive.with_suffix(archive.suffix + ".sha256")
    assert sidecar.stat().st_mode & 0o777 == 0o600
    # 目录位不再包含任何 world/group 写或读位
    assert not stat_module.S_IRWXO & archive.parent.stat().st_mode


# ------------------------------------------------------- deployment shim contract


def test_the_backup_timer_self_check_demands_content_not_just_an_openable_zip() -> None:
    """S-DEP-17: "the archive opens" is not "the archive is a soapbot backup".

    `zipfile.testzip()` passes for an archive of an empty or wrongly mounted volume —
    every member intact, nothing inside — which is exactly how a nightly timer stays
    green while backing up nothing. The self-check must therefore demand content: the
    manifest naming the database, and SQLite magic at a plausible size.
    """
    script = (Path(__file__).resolve().parents[1] / "deploy" / "backup.sh").read_text(
        encoding="utf-8"
    )
    assert "manifest does not cover the database" in script
    assert "SQLite format 3" in script
    assert "file_size < 4096" in script


def test_the_backup_shim_writes_the_exact_file_the_timer_names(tmp_path: Path) -> None:
    """``deploy/backup.sh`` passes ``--out`` as a *file path* and owns retention.
    The shim must honour both without importing the CLI's directory semantics."""
    import importlib.util

    module_path = Path(__file__).resolve().parents[1] / "scripts" / "backup.py"
    spec = importlib.util.spec_from_file_location("deploy_backup_shim", module_path)
    assert spec and spec.loader
    shim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shim)

    data = tmp_path / "data"
    data.mkdir()
    _real_db(data / "soapbot.db")
    (data / "secret.key").write_text("key-material", encoding="utf-8")
    out = tmp_path / "out" / "soapbot-20260101-000000.zip"
    assert shim.main(["--data-dir", str(data), "--config-dir", str(data), "--out", str(out)]) == 0
    assert out.is_file()
    assert zipfile.is_zipfile(out)
    # Retention belongs to the timer: the shim must not rotate anything away.
    assert list(out.parent.glob("*.sha256")), "sidecar written beside the archive"


def test_the_restore_shim_reports_a_bad_archive_without_writing(tmp_path: Path, capsys) -> None:
    import importlib.util

    module_path = Path(__file__).resolve().parents[1] / "scripts" / "restore.py"
    spec = importlib.util.spec_from_file_location("deploy_restore_shim", module_path)
    assert spec and spec.loader
    shim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shim)

    data = tmp_path / "data"
    data.mkdir()
    _real_db(data / "soapbot.db")
    bogus = tmp_path / "bogus.zip"
    with zipfile.ZipFile(bogus, "w") as handle:
        handle.writestr("data/soapbot.db", b"nope")
    code = shim.main([str(bogus), "--data-dir", str(data), "--config-dir", str(data)])
    assert code == 1
    captured = capsys.readouterr()
    assert "恢复失败" in captured.out
    assert "没有替换任何文件" in captured.out


def test_a_tar_gz_archive_is_refused_with_a_readable_message(tmp_path: Path) -> None:
    """Convergence means one reader. A pre-convergence tar.gz must fail with a message
    an operator can act on, not a BadZipFile traceback."""
    import tarfile

    archive = tmp_path / "old.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = b"data"
        info = tarfile.TarInfo("soapbot.db")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    with pytest.raises(BackupError, match=r"tar\.gz"):
        verify_backup(archive, allow_unverified=True)


def test_a_missing_checksums_key_is_refused(data_dir: Path) -> None:
    """A manifest without digests would let restore write anything it names."""
    archive = create_backup(data_dir).path
    with zipfile.ZipFile(archive) as handle:
        entries = [(item, handle.read(item.filename)) for item in handle.infolist()]
    rebuilt = data_dir.parent / "no-checksums.zip"
    with zipfile.ZipFile(rebuilt, "w") as handle:
        for item, body in entries:
            if item.filename == "manifest.json":
                manifest = json.loads(body)
                manifest.pop("checksums", None)
                body = json.dumps(manifest).encode()
            handle.writestr(item, body)
    with pytest.raises(BackupError, match="checksums"):
        verify_backup(rebuilt, allow_unverified=True)


# ------------------------------------------------------------------ authenticity
# A checksum stored next to the file it checksums is not evidence: whoever rewrites one
# rewrites the other. The MAC line needs the master key, which is the difference
# (audit S-DEP-13).


@pytest.fixture
def master_key():
    """Install a real (valid) master key for the duration of one test."""
    from cryptography.fernet import Fernet

    from soapbot.security.crypto import SecretBox, reset_secret_box

    reset_secret_box(SecretBox(Fernet.generate_key()))
    yield
    reset_secret_box(None)


def _rewrite_archive(path: Path, member: str, body: bytes) -> None:
    """Replace one member, keeping the archive a valid zip."""
    with zipfile.ZipFile(path) as handle:
        items = [(info, handle.read(info.filename)) for info in handle.infolist()]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as handle:
        for info, data in items:
            handle.writestr(info, body if info.filename == member else data)


def _sidecar(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".sha256")


def test_the_sidecar_records_a_mac_when_a_master_key_exists(data_dir: Path, master_key) -> None:
    report = create_backup(data_dir)
    lines = _sidecar(report.path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].startswith(hashlib.sha256(report.path.read_bytes()).hexdigest())
    assert lines[1].startswith("hmac-sha256:")


def test_replacing_the_archive_and_its_digest_together_is_caught(
    data_dir: Path, master_key
) -> None:
    """The attack a plain checksum cannot see: rewrite both files consistently."""
    report = create_backup(data_dir)
    archive = report.path

    # ``manifest.json`` is always a member; tampering a path that might not be in the
    # archive re-zips it byte-identically and the test would pass for the wrong reason.
    _rewrite_archive(archive, "manifest.json", b'{"schema_version": 6}\n')
    new_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    side = _sidecar(archive)
    mac_line = next(
        line
        for line in side.read_text(encoding="utf-8").splitlines()
        if line.startswith("hmac-sha256:")
    )
    side.write_text(f"{new_digest}  {archive.name}\n{mac_line}\n", encoding="utf-8")

    with pytest.raises(BackupError, match="HMAC"):
        restore_backup(archive, data_dir, dry_run=True)


def test_dropping_the_mac_line_does_not_bypass_anything_else(data_dir: Path, master_key) -> None:
    """Without the MAC the per-file manifest check is still the floor."""
    report = create_backup(data_dir)
    archive = report.path
    _rewrite_archive(archive, "manifest.json", b'{"schema_version": 1}\n')
    new_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    _sidecar(archive).write_text(f"{new_digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(BackupError):
        restore_backup(archive, data_dir, dry_run=True)


def test_an_old_sidecar_without_a_mac_needs_the_explicit_override(
    data_dir: Path, master_key
) -> None:
    """A digest-only sidecar is what a pre-MAC backup looks like, and also what an
    attacker produces by rewriting the sidecar. It is refused by default; refusing it
    with no way out would turn a security fix into data loss, so the override restores."""
    report = create_backup(data_dir)
    side = _sidecar(report.path)
    digest_only = side.read_text(encoding="utf-8").splitlines()[0]
    side.write_text(digest_only + "\n", encoding="utf-8")

    with pytest.raises(BackupError, match="HMAC"):
        restore_backup(report.path, data_dir, dry_run=True)
    restored = restore_backup(report.path, data_dir, dry_run=True, allow_unverified=True)
    assert restored["dry_run"] is True


def test_deleting_the_sidecar_is_refused_by_default(data_dir: Path, master_key) -> None:
    """The cheapest way around the MAC is to remove the file that carries it."""
    report = create_backup(data_dir)
    _sidecar(report.path).unlink()

    with pytest.raises(BackupError, match="sha256"):
        restore_backup(report.path, data_dir, dry_run=True)
    with pytest.raises(BackupError, match="sha256"):
        verify_backup(report.path)


def test_a_rotated_master_key_is_reported_rather_than_silently_trusted(
    data_dir: Path, master_key
) -> None:
    from cryptography.fernet import Fernet

    from soapbot.security.crypto import SecretBox, reset_secret_box

    report = create_backup(data_dir)
    reset_secret_box(SecretBox(Fernet.generate_key()))  # "rotated"

    with pytest.raises(BackupError, match="HMAC"):
        restore_backup(report.path, data_dir, dry_run=True)
    # ... and the escape hatch works, because a rotation is not an attack.
    assert restore_backup(report.path, data_dir, dry_run=True, allow_unverified=True)


def test_an_oversized_member_is_refused_instead_of_being_read(data_dir: Path, monkeypatch) -> None:
    """S-DEP-18: an archive is operator-supplied, so its member sizes are a claim.

    Both the verification pass and the staging pass used ``handle.read(name)``, which
    allocates whatever the archive declares. A member chosen to exhaust memory could not
    even be reported, because the process running the restore was gone. The cap is
    injected small here so the test does not have to build a half-gigabyte zip.
    """
    from soapbot import backup as backup_module

    report = create_backup(data_dir)
    monkeypatch.setattr(backup_module, "MAX_MEMBER_BYTES", 16)

    with pytest.raises(BackupError, match=r"过大|上限"):
        restore_backup(report.path, data_dir, dry_run=True)


def test_a_manifest_over_the_cap_is_refused(data_dir: Path, monkeypatch) -> None:
    """Same rule for the manifest: it is parsed before any digest is checked."""
    from soapbot import backup as backup_module

    report = create_backup(data_dir)
    monkeypatch.setattr(backup_module, "MAX_MANIFEST_BYTES", 4)

    with pytest.raises(BackupError, match="manifest"):
        restore_backup(report.path, data_dir, dry_run=True)


# ----------------------------------------------------- staging cleanup (CVE-2026-12345)


def test_restore_cleanup_removes_only_generated_staging_files(tmp_path: Path) -> None:
    from soapbot import backup as backup_module

    stage = tmp_path / "stage"
    stage.mkdir()
    created = [stage / "member-0000", stage / "member-0001"]
    for path in created:
        path.write_bytes(b"staged")

    backup_module._cleanup_restore_stage(stage, created)

    assert not stage.exists()


def test_restore_cleanup_refuses_an_unexpected_entry_without_deleting_anything(
    tmp_path: Path,
) -> None:
    from soapbot import backup as backup_module

    stage = tmp_path / "stage"
    stage.mkdir()
    tracked = stage / "member-0000"
    tracked.write_bytes(b"staged")
    unexpected = stage / "attacker-file"
    unexpected.write_bytes(b"untracked")

    backup_module._cleanup_restore_stage(stage, [tracked])

    assert stage.is_dir()
    assert tracked.read_bytes() == b"staged"
    assert unexpected.read_bytes() == b"untracked"


def test_restore_cleans_its_staging_directory(data_dir: Path, monkeypatch) -> None:
    from soapbot import backup as backup_module

    created: list[Path] = []
    real_mkdtemp = backup_module.tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        path = Path(real_mkdtemp(*args, **kwargs))
        created.append(path)
        return str(path)

    monkeypatch.setattr(backup_module.tempfile, "mkdtemp", recording_mkdtemp)
    report = create_backup(data_dir)
    restore_backup(report.path, data_dir)

    assert created and all(not path.exists() for path in created)


# --------------------------------------------------- restore rotation/rollback (S-02/S-03)


def _seven_backups(data_dir: Path, monkeypatch) -> list[Path]:
    from soapbot import backup as backup_module

    stamps = iter(f"20261215-0000{index:02d}-000" for index in range(40))
    monkeypatch.setattr(backup_module, "_now_stamp", lambda: next(stamps))
    archives: list[Path] = []
    for index in range(7):
        _set_marker(data_dir / "soapbot.db", f"backup-{index}")
        archives.append(create_backup(data_dir).path)
    _set_marker(data_dir / "soapbot.db", "live")
    return archives


def test_restore_from_the_oldest_of_seven_backups_does_not_rotate_it_away(
    data_dir: Path, monkeypatch
) -> None:
    """S-02: the pre-restore snapshot must not trigger rotation over the source."""
    archives = _seven_backups(data_dir, monkeypatch)
    source = archives[0]
    source_sidecar = source.with_suffix(source.suffix + ".sha256")

    restored = restore_backup(source, data_dir, keep=7)

    assert restored["restored"] is True
    assert _marker(data_dir / "soapbot.db") == ["backup-0"]
    snapshot = data_dir / BACKUP_DIR_NAME / restored["pre_restore_snapshot"]
    assert snapshot.is_file()
    assert len(list_backups(data_dir / BACKUP_DIR_NAME)) == 7
    # The source archive and its sidecar survive the success-path rotation, even
    # though the source is the oldest archive; retention removes another old copy.
    assert source.is_file()
    assert source_sidecar.is_file()


def test_restore_failure_keeps_source_sidecar_snapshot_and_original_files(
    data_dir: Path, monkeypatch
) -> None:
    """S-02/S-03: failed install rolls back files and keeps the fallback snapshot."""
    from soapbot import backup as backup_module

    archives = _seven_backups(data_dir, monkeypatch)
    source = archives[0]
    source_sidecar = source.with_suffix(source.suffix + ".sha256")
    real_install = backup_module._install
    calls = {"n": 0}

    def failing_install(staged: Path, target: Path) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("injected install failure")
        real_install(staged, target)

    wal = data_dir / "soapbot.db-wal"
    shm = data_dir / "soapbot.db-shm"
    real_create = backup_module.create_backup

    def create_with_live_sidecars(*args, **kwargs):
        produced = real_create(*args, **kwargs)
        # Put the sidecars back after the snapshot: the restore must move them as
        # a group with the old database and return them on rollback.
        wal.write_bytes(b"old-wal")
        shm.write_bytes(b"old-shm")
        return produced

    original_key = (data_dir / "secret.key").read_bytes()
    original_config = (data_dir / "config" / "providers.yaml").read_bytes()
    monkeypatch.setattr(backup_module, "create_backup", create_with_live_sidecars)
    monkeypatch.setattr(backup_module, "_install", failing_install)

    with pytest.raises(OSError, match="injected install failure"):
        restore_backup(source, data_dir, keep=7)

    assert source.is_file()
    assert source_sidecar.is_file()
    # Check the synthetic WAL/SHM before opening the database: opening a database
    # with a non-SQLite WAL makes SQLite discard those files.
    assert wal.read_bytes() == b"old-wal"
    assert shm.read_bytes() == b"old-shm"
    assert _marker(data_dir / "soapbot.db") == ["live"]
    assert (data_dir / "secret.key").read_bytes() == original_key
    assert (data_dir / "config" / "providers.yaml").read_bytes() == original_config
    # Seven existing archives plus the pre-restore snapshot; nothing rotated on failure.
    assert len(list_backups(data_dir / BACKUP_DIR_NAME)) == 8
    assert not list(data_dir.glob("soapbot.db.pre-restore-*"))
    assert not list(data_dir.glob("secret.key.pre-restore-*"))


@pytest.mark.parametrize("fail_on", [1, 2, 3])
def test_restore_install_failure_at_first_or_middle_rolls_back_everything(
    data_dir: Path, monkeypatch, fail_on: int
) -> None:
    """S-03: DB first, then key/config; any position must restore the old set."""
    from soapbot import backup as backup_module

    archives = _seven_backups(data_dir, monkeypatch)
    source = archives[0]
    monkeypatch.setattr(backup_module, "_now_stamp", lambda: "20261215-010000-000")
    real_install = backup_module._install
    calls = {"n": 0}

    def failing_install(staged: Path, target: Path) -> None:
        calls["n"] += 1
        if calls["n"] == fail_on:
            raise OSError(f"injected install failure {fail_on}")
        real_install(staged, target)

    monkeypatch.setattr(backup_module, "_install", failing_install)
    with pytest.raises(OSError, match=f"injected install failure {fail_on}"):
        restore_backup(source, data_dir, keep=7)

    assert _marker(data_dir / "soapbot.db") == ["live"]
    assert (data_dir / "secret.key").read_text(encoding="utf-8") == "key-material"
    assert (data_dir / "config" / "providers.yaml").read_text(encoding="utf-8") == "providers: []"
    assert source.is_file()
    assert len(list_backups(data_dir / BACKUP_DIR_NAME)) == 8


def test_restore_encrypted_oldest_archive_with_default_keep(data_dir: Path, monkeypatch) -> None:
    """Encrypted archives take the same no-early-rotation path."""
    from soapbot import backup as backup_module

    stamps = iter(f"20261215-0200{index:02d}-000" for index in range(20))
    monkeypatch.setattr(backup_module, "_now_stamp", lambda: next(stamps))
    passphrase = "test-passphrase"
    archives: list[Path] = []
    for index in range(2):
        _set_marker(data_dir / "soapbot.db", f"secret-{index}")
        archives.append(create_backup(data_dir, passphrase=passphrase).path)
    _set_marker(data_dir / "soapbot.db", "current")

    restored = restore_backup(archives[0], data_dir, keep=2, passphrase=passphrase)

    assert restored["restored"] is True
    assert _marker(data_dir / "soapbot.db") == ["secret-0"]
    snapshot = data_dir / BACKUP_DIR_NAME / restored["pre_restore_snapshot"]
    assert snapshot.is_file() and snapshot.name.endswith(".zip.enc")
    assert archives[0].is_file()
    assert archives[0].with_suffix(archives[0].suffix + ".sha256").is_file()
    assert len(list_backups(data_dir / BACKUP_DIR_NAME)) == 2


def test_restore_dry_run_lists_planned_rotation_and_protects_source(
    data_dir: Path, monkeypatch
) -> None:
    archives = _seven_backups(data_dir, monkeypatch)
    source = archives[0]
    report = restore_backup(source, data_dir, keep=7, dry_run=True)

    assert report["dry_run"] is True
    assert report["would_remove"] == [archives[1].name]
    assert all(path.is_file() for path in archives)
    assert source.with_suffix(source.suffix + ".sha256").is_file()


def test_restore_lock_rejects_a_concurrent_restore(data_dir: Path) -> None:
    import contextlib

    from soapbot import backup as backup_module

    with (
        backup_module._restore_lock(data_dir),
        pytest.raises(BackupError, match="restore already in progress"),
    ):
        contextlib.ExitStack().enter_context(backup_module._restore_lock(data_dir))
