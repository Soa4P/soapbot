"""Seeding the runtime config directory from the shipped template.

The panel writes configuration, so that directory is on the writable volume. What the
image ships is a template, copied once. These tests pin the two properties that make
that safe: an existing file is never overwritten, and a missing template is not an error
(a deployment may mount nothing at all and configure everything by hand).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from soapbot.config import Settings
from soapbot.core.config_seed import seed_config_dir


def test_a_relative_config_dir_follows_the_data_dir(tmp_path: Path) -> None:
    """The shipped template says `./config`, which a service resolves against its working
    directory — i.e. the checkout, i.e. the template. Editing there is undone by the next
    `git pull`, which is exactly what this redirect exists to prevent."""
    settings = Settings(
        data_dir=tmp_path / "data",
        config_dir=Path("config"),
        config_template_dir=tmp_path / "config",
    )
    assert settings.config_dir == tmp_path / "data" / "config"


def test_an_explicit_config_dir_is_left_alone(tmp_path: Path) -> None:
    """Someone who mounted a config volume meant that path, not a guess about it."""
    mounted = tmp_path / "mounted-config"
    settings = Settings(
        data_dir=tmp_path / "data",
        config_dir=mounted,
        config_template_dir=tmp_path / "config",
    )
    assert settings.config_dir == mounted


def test_copies_missing_files(tmp_path: Path) -> None:
    template = tmp_path / "template"
    template.mkdir()
    (template / "providers.yaml").write_text("providers: []\n", encoding="utf-8")
    (template / "adapters.yaml").write_text("adapters: []\n", encoding="utf-8")
    target = tmp_path / "runtime"

    copied = seed_config_dir(target, template)

    assert sorted(copied) == ["adapters.yaml", "providers.yaml"]
    assert (target / "providers.yaml").read_text(encoding="utf-8") == "providers: []\n"


def test_never_overwrites_an_edited_file(tmp_path: Path) -> None:
    """The whole point of seeding: the operator's edit outlives a container rebuild."""
    template = tmp_path / "template"
    template.mkdir()
    (template / "providers.yaml").write_text("providers: []\n", encoding="utf-8")
    target = tmp_path / "runtime"
    target.mkdir()
    (target / "providers.yaml").write_text("providers: [mine]\n", encoding="utf-8")

    copied = seed_config_dir(target, template)

    assert copied == []
    assert "mine" in (target / "providers.yaml").read_text(encoding="utf-8")


def test_missing_template_is_not_an_error(tmp_path: Path) -> None:
    assert seed_config_dir(tmp_path / "runtime", tmp_path / "nope") == []
    assert (tmp_path / "runtime").is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits; Windows has no 0600")
def test_seeded_files_are_not_group_or_world_readable(tmp_path: Path) -> None:
    """``mcp.yaml`` can carry env secrets for a child process (audit S-AIM-09).

    ``shutil.copyfile`` creates the destination with ``0666 & ~umask`` — 0644 on a
    default host. Inside a 0700 data directory that is not reachable by other
    accounts, but the directory mode is a separate deployment decision and this file
    should not depend on it.
    """
    template = tmp_path / "template"
    template.mkdir()
    (template / "mcp.yaml").write_text("servers: []\n", encoding="utf-8")
    target = tmp_path / "runtime"

    assert seed_config_dir(target, template) == ["mcp.yaml"]

    mode = (target / "mcp.yaml").stat().st_mode & 0o777
    assert mode & 0o077 == 0, f"seeded file is {oct(mode)}, expected 0600"
