"""只使用临时更新缓存，验证自动清理和文件系统边界。"""
from pathlib import Path
import os
import subprocess
import sys

import pytest

from coinpilot_ai.updates.cache import cleanup_update_cache
from coinpilot_ai.updates.client import UpdateClient


def make_download(root: Path, version: str, *, partial: bool = False) -> Path:
    folder = root / f"release-{version}"
    folder.mkdir(parents=True)
    suffix = ".part" if partial else ""
    installer = folder / f"CoinPilotAI-Setup-{version}-x64.exe{suffix}"
    installer.write_bytes(b"offline installer")
    return installer


def test_startup_cleans_installed_versions_and_incomplete_downloads(app, tmp_path):
    root = tmp_path / "updates"
    old = make_download(root, "0.1.0")
    installed = make_download(root, "0.2.0.0")
    pending = make_download(root, "0.3.0")
    partial = make_download(root, "0.4.0", partial=True)
    token = "a" * 32
    for suffix in (f"install-{token}.ps1", f"{token}.ready", f"{token}.error"):
        (installed.parent / suffix).write_text("test")
    client = UpdateClient(root, {"proxy_enabled": False}, current="0.2.0")
    try:
        assert not old.parent.exists() and not installed.parent.exists()
        assert not partial.parent.exists()
        assert pending.read_bytes() == b"offline installer"
        assert client.state == "idle" and client.reply is None
    finally:
        client.close()
        client.deleteLater()
        app.processEvents()


def test_cleanup_only_removes_recognized_flat_release_cache(tmp_path):
    root = tmp_path / "updates"
    old = make_download(root, "0.1.0")
    mixed = make_download(root, "0.2.0")
    unknown = mixed.parent / "personal.txt"
    unknown.write_text("keep")
    nested = root / "release-nested" / "data"
    nested.mkdir(parents=True)
    data = nested / "CoinPilotAI-Setup-0.1.0-x64.exe"
    data.write_bytes(b"keep")
    other = root / "unrelated"
    other.mkdir()
    outside = tmp_path / "settings.json"
    outside.write_text("keep")
    cleanup_update_cache(root)
    assert not old.parent.exists()
    assert mixed.exists() and unknown.read_text() == "keep"
    assert data.read_bytes() == b"keep" and other.exists()
    assert outside.read_text() == "keep"


def test_locked_installer_preserves_helper_and_does_not_block_other_cleanup(tmp_path, monkeypatch):
    root = tmp_path / "updates"
    locked = make_download(root, "0.1.0")
    other = make_download(root, "0.2.0")
    ready = locked.parent / ("a" * 32 + ".ready")
    ready.write_text("ready")
    original = Path.unlink

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path == locked:
            raise PermissionError("installer in use")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    cleanup_update_cache(root)
    assert locked.exists() and ready.read_text() == "ready"
    assert not other.parent.exists()
    monkeypatch.setattr(Path, "unlink", original)
    cleanup_update_cache(root)
    assert not locked.parent.exists()


@pytest.mark.parametrize("position", ["root", "folder", "file"])
def test_cleanup_does_not_follow_symlinks(tmp_path, position):
    outside = tmp_path / "outside"
    installer = make_download(outside, "0.1.0")
    root = tmp_path / "updates"
    try:
        if position == "root":
            root.symlink_to(outside, target_is_directory=True)
        elif position == "folder":
            root.mkdir()
            (root / "release-linked").symlink_to(installer.parent, target_is_directory=True)
        else:
            folder = root / "release-linked"
            folder.mkdir(parents=True)
            (folder / installer.name).symlink_to(installer)
    except OSError:
        pytest.skip("当前 Windows 用户没有符号链接创建权限")
    cleanup_update_cache(root)
    assert installer.read_bytes() == b"offline installer"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junction 边界")
@pytest.mark.parametrize("position", ["root", "folder", "nested"])
def test_cleanup_does_not_follow_junctions(tmp_path, position):
    outside = tmp_path / "outside"
    installer = make_download(outside, "0.1.0")
    root = tmp_path / "updates"
    link = (root if position == "root" else root / "release-linked" if position == "folder"
            else root / "release-linked" / "nested")
    link.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        "$ErrorActionPreference = 'Stop'; New-Item -ItemType Junction -Path $env:TEST_UPDATE_LINK "
        "-Target $env:TEST_UPDATE_TARGET | Out-Null",
    ], env=dict(os.environ, TEST_UPDATE_LINK=str(link), TEST_UPDATE_TARGET=str(installer.parent)),
        check=True, capture_output=True)
    try:
        cleanup_update_cache(root)
        assert link.is_junction()
        assert installer.read_bytes() == b"offline installer"
    finally:
        link.rmdir()  # 只移除 junction 本身，不递归遍历链接目标。


def test_missing_cache_is_not_created(tmp_path):
    root = tmp_path / "updates"
    cleanup_update_cache(root)
    assert not root.exists()
